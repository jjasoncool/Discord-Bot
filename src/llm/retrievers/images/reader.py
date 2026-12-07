"""把一張圖變成文字：有讀字模型就讓它讀原尺寸的圖塊；沒有就由主模型自己看圖。

架構定位：服務層（`llm.retrievers.images`），依賴 `LLMService`、`llm.preprocess.image_slices`／`vision_image`、
  `utils.owner_alerts`／`hot_files`／`chinese_text`、`sys_settings`（開關 `ocr_autoload_mode`、維護時段）；不 import discord、
  不碰資料庫。
  上層：一篇文章的圖（`document_images`）；介面層每分鐘的檢查（`commands.owner_alert_commands` 叫 `watch_ocr`）與狀態面板
  （`ocr_watch`）。下層：`LLMService.chat_raw`（它自己排顯示卡閘門）、`loaded_models`／`load_ocr_model`／`pin_model`。

介面：
- `ocr_probe_messages(settings)`：讓讀字模型讀一張很小的白圖的請求（重測、模型常駐載回讀字模型後確認都用）。
- `ImageReader(llm, settings)`。
- `await reader.available_ocr()`：現在能用的讀字模型名稱；沒設定、沒載入、查不到載入狀態、剛出過錯都回 None。
  `await reader.ocr_still_loaded(model)`：讀每一張之前再問一次（一題讀好幾張的途中可能被卸掉）。
  `resume_ocr()`：取消出錯後的停用。`ocr_paused()`／`ocr_paused_seconds()`：讀字模型是不是剛出錯、停用中、還剩幾秒
  （同一題讀到一半停用時，上層照沒有讀字模型處理）。
- `await reader.probe_ocr()` → `RetestResult`：群主按重測時真的讓讀字模型讀一張很小的圖（查不到狀態、等不到閘門是
  `untested`）；順便清掉自動載入的停用。
- `await reader.watch_ocr(now=)`：每分鐘一次：記下讀字模型在不在、行程、不見與回來的時刻，不見了私訊群主；開關
  `ocr_autoload_mode` 開著時守門都過就把它載回、在但沒釘選就釘選。`ocr_watch()` → `OcrWatch`：最近一次看到的樣子（面板用）。
- `await reader.read(data, ocr_model=, trace=)` → `ImageReading`（文字、用什麼讀的、狀態、細節）。狀態 `unreadable`
  （`NOT_IMAGE` 不是圖、`BROKEN` 圖檔不完整）是下載到的東西有問題，呼叫端當成這次沒抓到，不要存成讀過。
  這張圖本身讓模型讀不了（讀字模型回 4xx、寫到長度上限卻一個字都沒有、讀字模型出錯而這張的時間也到了）丟
  `ImageReadError`：呼叫端記成這張的暫時失敗，不是讀字模型壞了。
- `await reader.organize(raw, data, trace=)`：主模型對照縮圖把讀出來的字分段；做不到回 None（「看原圖分段」用）。
- `read_method(engine, model)`：一次讀圖的「讀法」標籤（引擎、模型、`READ_VERSION`），存放用它判斷存好的字要不要重讀。
- `ALERT_KIND`：讀字模型不能用時通知群主用的種類。

規則：
- 呼叫端不要拿著顯示卡閘門叫這裡：每次叫模型由 `chat_raw` 自己排隊，拿著再叫會卡死。
- 讀圖時讀字模型只查「是不是已經載入」，不叫後端去載入它（載入要等好幾秒、拿著閘門，不放在回答的路上）；請求出錯
  也不讓後端重開它（`self_heal=False`）。後端說不出它有沒有載入（查不到狀態）也當成不在：讀字請求送到沒載入的模型，
  Lemonade 會自己去載入它。不在的時候由每分鐘的檢查（`watch_ocr`）處理。
- 讀字模型不在時只在第一次發現時私訊群主（之後只是面板上的黃燈），載回來時再說一聲。「通知過了」看警報還在不在：
  警報被解除（開關關掉、重測）之後再發現不在，重新登記、私訊一次。
- 讀字模型出錯（5xx、等回應逾時、行程卡死）就停用一段時間（`ocr_retry_seconds`），這段時間都由主模型讀，不重試；
  呼叫端交進來的 `ocr_model` 在停用期間也不用（同一篇文章讀到一半出錯，後面幾張直接由主模型讀）。整個後端連不上
  （`is_disconnected`）不算讀字模型壞了：不停用、不通知，照原錯誤往外丟（主模型一樣連不上）。回 4xx 是這張圖的
  請求有問題（太大、格式），不算讀字模型壞了：不停用、不通知，丟 `ImageReadError`。寫到長度上限卻一個字都沒有
  （後端丟 `kind="length"`）也一樣，照「分兩塊重讀、還是沒字就算這張的問題」處理。
- 主模型也出錯（後端連不上、逾時）照樣往外丟，由上層決定停手還是記在這張圖上。
- 一張圖最多讀 `image_max_seconds` 秒：時間到了停在那一塊，讀到的照回、標「只讀了前面一部分」與 `incomplete`
  （上層下次有讀字模型時整張重讀）。讀字模型讀到一半出錯時也一樣：前面讀到的塊照回、標 `incomplete`，不丟掉讀到的
  再請主模型從頭讀；一塊都還沒讀到才換主模型讀，時間也到了就丟 `ImageReadError`。
- 有一塊寫到長度上限（讀字模型分兩塊重讀後仍是，或主模型自己讀時）在細節標 `cut_short`：上層告訴模型這張少了一段。

例外與決策：
- 讀字模型讀完就回，預設不再請主模型對照縮圖分段（設定 `organize`）：讀字模型只照位置吐字、不分區塊，分段能補上
  「這一塊是誰的」；但那一步要再佔一次主模型，整張圖花的時間就和主模型自己讀差不多，同一批問題答對的題數幾乎沒有多。
  拿這段字去回答的模型本來就會讀它，圖上有寫出各區塊的順序時它自己對得起來。
- bot 自己載回讀字模型只在每分鐘的檢查裡、開關 `ocr_autoload_mode` 開著、守門都過時做：這版後端載入失敗會把所有模型
  都卸掉，所以要不在滿 `ocr_autoload_after_seconds`（剛好在重開、群主在換時不插手；從這個行程第一次看到不在算起）、
  後端 `ocr_autoload_quiet_seconds` 內沒壞過（顯示卡裝置剛掉時載入最容易失敗）、主模型與向量模型都在（剛被清空過先別動）、
  不在維護時段。失敗一次就停到群主按重測並私訊群主（health 顯示別顆也跟著不見就寫明可能清空了全部模型），不重試。
  自癒的重開（先卸載再載入）也是載入，所以讀字模型的請求照舊不自癒：壞了就停用、改由主模型讀、通知群主。
- 釘選只擋「格子滿了被擠掉」，擋不住行程死掉（行程死掉後 health 不列它、沒人叫就一直不在），所以還是每分鐘看。釘選跟著行程，
  開關開著時看到它在但沒釘（行程換過）也釘；同一個行程釘失敗不每分鐘再試。
- 每分鐘的檢查查不到後端狀態時只記下來、不私訊、不載：整台連不上由狀態面板「模型後端」那一項管。
- 讀字模型一塊寫到長度上限、而這張圖只有一塊：改分成上下兩塊（倍率不變）重讀一次。它的上下文不長，影像本身就佔掉大半。
- 重測用一張很小的白圖真的請讀字模型讀一次（拿閘門、等有上限、不重試、不自癒，`LLMService.probe_as_is`）：只看
  health 列著它不夠，後端裝置掉了時 health 照樣列著；不能用 `LLMService.probe`，它會照一般路徑叫後端重開那顆模型。
- 一個畫面大小的圖給讀字模型時放大再分格（`image_slices`），給主模型自己看時不放大：主模型讀一格要好幾十秒，
  放大後格數變成好幾倍，一張圖就要好幾分鐘。
- 有開分段時，主模型整理失敗就回讀字模型的原文（沒分段也比沒有好）；整理用的縮圖做不出來時也一樣。
- 讀完把混進來的簡體與日文字形換回繁體（`utils.chinese_text.traditional_glyphs`，只換 Big5 裡沒有的字）：讀字模型
  讀繁體圖也常寫出「装」「撃」。照官網公告校正名稱不在這裡做：名單會隨新角色、新武器一直變，存起來的是校正前的字，
  每次拿出來給模型時才校正（`document_images`）。
- 切圖、提示詞、輸出整理的做法改了，就把 `READ_VERSION` 加一：存好的字會在下次讀到那篇時照新做法重讀，不必手動清資料庫。
- 只讀字，不描述圖在畫什麼：讀字模型只會讀字；主模型的兩份提示詞也都要求只寫圖上有的字。圖夠大、讀出來的字卻很少
  （地圖、立繪）時在細節裡標 `mostly_graphic`，讓上一層告訴模型答案可能在圖形裡。
- 動圖不讀：反應用的動圖沒有要讀的字。
- 讀字模型會把圈號寫成排版語法（`$ \\textcircled{1} $`），回字前換回「①」：攻略的手法步驟都用圈號編號。
- 放大分格後常有整格沒有字：讀字模型這時會回一個空的程式碼框或一句英文「這張圖沒有文字」（一批 247 塊裡 12 塊），
  這兩種都當成沒有字，不交給主模型。
"""
from __future__ import annotations

import asyncio
import base64
import logging
import math
import re
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
from io import BytesIO
from typing import Any, Callable, Optional

from PIL import Image

from llm.client.http_client import LlmAPIError, LlmConnectionError, LlmTimeoutError, backend_message, is_disconnected
from llm.preprocess.image_slices import (
    Slice, SlicePlan, SliceRules, decode, plan_halves, plan_slices, render,
)
from llm.preprocess.vision_image import DOWNLOAD_FORMATS, fit_for_vision
from services.llm_service import TRUNCATED_NOTE, LLMService, find_loaded
from sys_settings import switches
from sys_settings.llm_settings import AskAIImageReadSettings
from sys_settings.time_settings import APP_TZ, MAINTENANCE_END, MAINTENANCE_START, in_maintenance
from utils import hot_files, owner_alerts
from utils.owner_alerts import RetestResult
from utils.chinese_text import traditional_glyphs

logger = logging.getLogger(__name__)

ALERT_KIND = "image_read"
OCR, VISION, NONE = "ocr", "vision", "none"
#: 下載到的東西解不出圖（`unreadable` 的兩種原因）：不是圖（網頁、壞資料）、圖檔不完整（多半沒下載完）
NOT_IMAGE, BROKEN = "不是圖", "圖檔不完整"
_DECODE_PROBLEMS = {"animated": ("skipped", "動圖"), "too_big": ("skipped", "太大"),
                    "not_image": ("unreadable", NOT_IMAGE), "broken": ("unreadable", BROKEN)}
#: 讀法的版本：切圖、提示詞、輸出整理改了就加一，存好的字下次讀到那篇時會照新做法重讀
READ_VERSION = 1
#: 提示詞要模型在圖上沒字時回的那一句
NO_TEXT = "（圖上沒有文字）"
#: 聊天模板、提示詞本身佔的長度（估）
_PROMPT_OVERHEAD_TOKENS = 64
#: 主模型自己看圖的提示詞檔讀不到時用的
_DEFAULT_SELF_PROMPT = "請把圖上的文字照版面整理成純文字。只寫圖上有的字，看不清楚的用「□」代替，不要加說明。"

_MODEL_ERRORS = (LlmAPIError, LlmTimeoutError, LlmConnectionError)
#: 讀字模型在沒有字的格子上有時回一個空的程式碼框，或一句英文說圖上沒有字
_FENCE_LINE = re.compile(r"^\s*```[A-Za-z]*\s*$")
_NO_TEXT_SENTENCE = re.compile(r"^(the|this) image\b.*\b(no|not)\b.*\btext\b", re.IGNORECASE | re.DOTALL)
#: 讀字模型把圈號寫成排版語法
_CIRCLED_MARKUP = re.compile(r"\$\s*\\textcircled\{(\d{1,2})\}\s*\$")
_CIRCLED = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"


@dataclass(frozen=True)
class ImageReading:
    text: str
    #: `ocr`（讀字模型，有開分段時再經主模型整理）、`vision`（主模型自己看圖）、`none`（沒讀）
    engine: str
    model: str
    #: `ok` 有讀到字、`empty` 圖上沒有字、`skipped` 太小、太大或動圖（圖本身如此，不必再讀）、
    #: `unreadable` 下載到的東西解不出圖（可能只是這次沒抓好）
    status: str
    detail: dict[str, Any] = field(default_factory=dict)


def read_method(engine: str, model: str) -> str:
    """一次讀圖的讀法標籤：引擎、模型、讀法版本。兩筆標籤一樣，代表用同一種方法讀的。"""
    return f"{engine}:{model}:v{READ_VERSION}"


@dataclass(frozen=True)
class OcrWatch:
    """每分鐘的檢查最近一次看到的讀字模型（狀態面板只讀這份、不打網路）。時刻都是 `time.time()`。"""
    #: 上次查的時刻；None＝還沒查過
    checked_at: Optional[float] = None
    #: `present` 在、`absent` 不在、`unknown` 查不到後端狀態
    state: str = ""
    pid: Optional[int] = None
    pinned: Optional[bool] = None
    #: 不在的話從什麼時候起（這個行程第一次看到不在）
    missing_since: Optional[float] = None
    #: 自動載入在等什麼（守門沒過的那一條、上次等不到閘門）
    waiting: str = ""
    #: 自動載入失敗、停到群主按重測：失敗的原因
    stopped: str = ""


#: 還沒有哪個行程釘失敗過
_NO_PID = object()


class ImageReadError(Exception):
    """這張圖本身讓模型讀不了（不是模型壞了）：呼叫端記成這張的暫時失敗、其他張照讀。"""


class _OcrFailed(Exception):
    """讀字模型那一步出錯（和主模型整理出錯分開：後者不算讀字模型壞了）；`texts` 是出錯前已經讀到的那幾塊。
    `retired`＝請求沒送出：讀字模型剛從設定檔換下來（`model_swap`），不是讀字模型壞了，不暫停、不私訊。"""

    def __init__(self, message: str, texts: Optional[list[str]] = None, *, retired: bool = False) -> None:
        super().__init__(message)
        self.texts = list(texts or [])
        self.retired = retired


class ImageReader:
    def __init__(self, llm: LLMService, settings: Optional[AskAIImageReadSettings] = None, *,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._llm = llm
        self.settings = settings or AskAIImageReadSettings()
        self._clock = clock
        #: 讀字模型出過錯，這個時刻之前不再用它
        self._ocr_down_until = 0.0
        #: 上次問的時候讀字模型不在（沒載入、查不到）：只在變成不在的那一次私訊群主，載回來時再說一聲
        self._ocr_absent = False
        #: 每分鐘的檢查看到的樣子（`ocr_watch` 給面板）；不在的起點另記一份 `self._clock()` 的，算不在多久用
        self._watch = OcrWatch()
        self._missing_since: Optional[float] = None
        #: 釘選失敗過的那個行程：同一個行程不每分鐘再試
        self._pin_failed_pid: object = _NO_PID

    # ---------- 讀字模型能不能用 ----------

    async def available_ocr(self) -> Optional[str]:
        model = self._llm.resolve_ocr_model()
        if not model or self._clock() < self._ocr_down_until:
            return None
        return model if await self.ocr_still_loaded(model) else None

    async def ocr_still_loaded(self, model: str) -> bool:
        """後端說這顆讀字模型現在載入著。說沒有、或查不到狀態都算不在：第一次發現時私訊群主，之後只留著警報（面板黃燈）；
        不在之後又載回來時說一聲。"""
        loaded = await self._llm.model_loaded(model)
        if loaded is True:
            self._note_present(model)
            return True
        self._note_absent(model, "沒有載入" if loaded is False else "查不到有沒有載入（後端的狀態查詢沒有回應）")
        return False

    def _note_absent(self, model: str, why: str) -> None:
        """讀字模型不在：第一次發現時私訊群主（之後只留著警報、面板黃燈）。"""
        # 「已經通知過」跟著警報本身走：警報被解除了（開關關掉、重測），再發現不在就重新登記、私訊一次，
        # 不然面板一直是綠燈，讀圖卻都由主模型代讀
        noticed = self._ocr_absent and owner_alerts.is_active(ALERT_KIND, "ocr")
        self._ocr_absent = True
        if not noticed:
            owner_alerts.emit(ALERT_KIND, "ocr", f"讀字模型 {model} {why}，讀圖改由主模型自己看（比較慢、小字比較容易錯）。"
                              + self._absent_next_step(), severity="warning")
            logger.warning("讀字模型 %s %s，讀圖改由主模型自己看", model, why)

    def _absent_next_step(self) -> str:
        """讀字模型不在時，私訊裡接下來會怎樣的那一句（看自動載入開不開、停了沒）。"""
        s = self.settings
        if switches.current().ocr_autoload_mode != "on":
            return "要用它的話請在後端的介面把它載入（或打開開關 ocr_autoload_mode 讓 bot 自己載回），載回來會再通知。"
        if self._watch.stopped:
            return f"上次自己載回失敗（{self._watch.stopped}），自動載入停用中：請在後端載入，或修好後按「重新偵測」。"
        return (f"不在滿 {int(s.ocr_autoload_after_seconds // 60)} 分鐘、後端 {int(s.ocr_autoload_quiet_seconds // 60)} 分鐘內"
                "沒壞過、主模型與向量模型都在、不在維護時段時，bot 會自己載回；載回來會再通知。")

    def _note_present(self, model: str) -> None:
        """讀字模型載入著：之前發現它不在、警報還在，就說一聲載回來了（順便解除）；沒在停用就解除警報。"""
        if self._ocr_absent:
            self._ocr_absent = False
            if owner_alerts.is_active(ALERT_KIND, "ocr"):
                owner_alerts.inform(ALERT_KIND, "ocr", f"讀字模型 {model} 載回來了，讀圖改回由它讀。")
                return
        if not self.ocr_paused():
            owner_alerts.resolve(ALERT_KIND, "ocr")

    def resume_ocr(self) -> None:
        """群主重測確認讀字模型好了：不等停用的時間到，下一張就用回它。"""
        self._ocr_down_until = 0.0

    def ocr_paused(self) -> bool:
        """讀字模型剛出過錯、還在停用中。"""
        return self._clock() < self._ocr_down_until

    def ocr_paused_seconds(self) -> float:
        """停用還剩幾秒（沒停用是 0）。"""
        return max(0.0, self._ocr_down_until - self._clock())

    async def probe_ocr(self) -> RetestResult:
        """真的讓讀字模型讀一張很小的白圖：health 列著才送，拿閘門、等有上限、不重試、不自癒。成功就取消停用。
        查不到載入狀態、等不到閘門都是「這次沒測到」（`untested`），不是壞了。"""
        model = self._llm.resolve_ocr_model()
        if not model:
            return RetestResult(False, "沒有設定讀字模型（llm_runtime_config.json 的 ocr_model）")
        # 群主按了重測（多半修好了）：自動載入的停用與釘選失敗的紀錄都清掉，下一分鐘的檢查照常再試
        stopped = self._watch.stopped
        self._watch = replace(self._watch, stopped="")
        self._pin_failed_pid = _NO_PID
        loaded = await self._llm.model_loaded(model)
        if loaded is None:
            return RetestResult(False, f"查不到 {model} 有沒有載入（後端的狀態查詢沒有回應），這次沒測成", untested=True)
        if loaded is False:
            if switches.current().ocr_autoload_mode == "on":
                return RetestResult(False, f"讀字模型 {model} 沒有載入；" + ("已解除自動載入的停用，" if stopped else "")
                                    + "每分鐘的檢查守門過了就會自己載回")
            return RetestResult(False, f"讀字模型 {model} 沒有載入：請在後端的介面載入，或打開開關 ocr_autoload_mode "
                                       "讓 bot 自己載回")
        result = await self._llm.probe_as_is(model, messages=await self._tiny_probe_messages(),
                                             timeout=self.settings.probe_timeout_seconds)
        if result.busy:
            return RetestResult(False, result.detail, untested=True)
        if not result.ok:
            return RetestResult(False, f"讀字模型 {model} 讀不了一張小圖：{result.detail}"[:200])
        self.resume_ocr()
        self._note_present(model)
        return RetestResult(True, f"讀字模型 {model} 讀了一張小圖（{result.seconds:.1f} 秒）")

    async def _tiny_probe_messages(self) -> list[dict[str, Any]]:
        return await asyncio.to_thread(ocr_probe_messages, self.settings)

    # ---------- 每分鐘的檢查 ----------

    def ocr_watch(self) -> OcrWatch:
        """每分鐘的檢查最近一次看到的讀字模型（狀態面板讀；不打網路）。"""
        return self._watch

    async def watch_ocr(self, *, now: Optional[datetime] = None) -> None:
        """每分鐘一次（介面層的定期工作，/askai 的讀圖開關開著才叫）：查一次後端載著哪些模型，記下讀字模型在不在、行程、
        不見與回來的時刻；不見了私訊群主（只在第一次）。開關 `ocr_autoload_mode` 開著時：不在而守門都過就載回，
        在但沒釘選就釘選。查不到後端狀態只記下、不私訊不載。"""
        model = self._llm.resolve_ocr_model()
        if not model:
            self._watch, self._missing_since = OcrWatch(stopped=self._watch.stopped), None
            return
        snapshot = await self._llm.loaded_models()
        checked = time.time()
        if snapshot is None:
            self._watch = replace(self._watch, checked_at=checked, state="unknown")
            return
        autoload = switches.current().ocr_autoload_mode == "on"
        entry = find_loaded(snapshot, model)
        if entry is not None:
            await self._seen_present(model, entry, checked, autoload=autoload)
            return
        self._seen_absent(model, checked)
        if not autoload or self._watch.stopped:
            self._watch = replace(self._watch, waiting="")
            return
        blocked = await self._autoload_blocked(snapshot, now or datetime.now(APP_TZ))
        if blocked:
            if blocked != self._watch.waiting:
                logger.info("讀字模型 %s 不在，先不自己載回：%s", model, blocked)
            self._watch = replace(self._watch, waiting=blocked)
            return
        await self._autoload(model)

    async def _seen_present(self, model: str, entry: dict[str, Any], checked: float, *, autoload: bool) -> None:
        pid = entry.get("pid") if isinstance(entry.get("pid"), int) else None
        pinned = entry.get("pinned") if isinstance(entry.get("pinned"), bool) else None
        before = self._watch
        if self._missing_since is not None:
            logger.warning("讀字模型 %s 回來了：不在了約 %d 分鐘（行程 %s→%s）", model,
                           int((self._clock() - self._missing_since) // 60), before.pid, pid)
        elif before.pid is not None and pid is not None and pid != before.pid:
            logger.warning("讀字模型 %s 的行程換了（%s→%s）", model, before.pid, pid)
        self._missing_since = None
        self._watch = replace(before, checked_at=checked, state="present", pid=pid, pinned=pinned, missing_since=None,
                              waiting="")
        self._note_present(model)
        if autoload and pinned is False and pid != self._pin_failed_pid:
            await self._pin(model, pid)

    async def _pin(self, model: str, pid: Optional[int]) -> None:
        """釘住讀字模型（行程換過、或別人載回來的沒有釘）；同一個行程失敗過就不再試。"""
        try:
            await self._llm.pin_model(model)
        except _MODEL_ERRORS as exc:
            self._pin_failed_pid = pid
            logger.warning("讀字模型 %s 釘選失敗（行程 %s）：%s；同一個行程不再試", model, pid, backend_message(exc) or exc)
            return
        self._watch = replace(self._watch, pinned=True)
        logger.info("讀字模型 %s 已釘選（行程 %s）：格子滿了也不會被擠掉", model, pid)

    def _seen_absent(self, model: str, checked: float) -> None:
        before = self._watch
        missing_since = before.missing_since
        if self._missing_since is None:
            self._missing_since, missing_since = self._clock(), checked
            logger.warning("讀字模型 %s 不在了（上次看到的行程 %s）", model, before.pid)
        self._watch = replace(before, checked_at=checked, state="absent", pinned=None, missing_since=missing_since)
        self._note_absent(model, "沒有載入")

    def _required_models(self) -> list[str]:
        """讀字模型自己載回前要在的模型：主模型、向量模型（它們不在代表後端剛被清空過，或正在換模型）。"""
        return [name for name in (self._llm.resolve_request_model(), self._llm.resolve_embed_model()) if name]

    async def _autoload_blocked(self, snapshot: dict[str, dict[str, Any]], now: datetime) -> Optional[str]:
        """守門：哪一條沒過就回那一條的說明，都過了回 None。"""
        s = self.settings
        if in_maintenance(now):
            return f"維護時段（{MAINTENANCE_START:%H:%M}～{MAINTENANCE_END:%H:%M}）不載"
        missing = self._clock() - (self._missing_since if self._missing_since is not None else self._clock())
        if missing < s.ocr_autoload_after_seconds:
            return (f"不在才 {int(missing // 60)} 分鐘，滿 {int(s.ocr_autoload_after_seconds // 60)} 分鐘才載"
                    "（可能剛好在重開或有人在換）")
        trouble = await self._llm.backend_trouble(s.ocr_autoload_quiet_seconds)
        if trouble:
            return f"後端最近壞過（{trouble}），{int(s.ocr_autoload_quiet_seconds // 60)} 分鐘內沒再壞才載"
        missing_models = [name for name in self._required_models() if find_loaded(snapshot, name) is None]
        if missing_models:
            return f"{'、'.join(missing_models)} 不在（後端可能剛被清空過），等它們回來再載"
        return None

    async def _autoload(self, model: str) -> None:
        """請 `LLMService.load_ocr_model` 載回來。成功：取消停用、一行通知（順便解除警報）；失敗：停到群主按重測、私訊群主；
        等不到閘門、進閘門後守門沒過：記下來，下一分鐘再看。"""
        s = self.settings
        logger.warning("讀字模型 %s 不在約 %d 分鐘，自己載回", model,
                       int((self._clock() - (self._missing_since or self._clock())) // 60))
        result = await self._llm.load_ocr_model(
            verify_messages=await self._tiny_probe_messages(), require=self._required_models(),
            gate_seconds=s.ocr_autoload_gate_seconds, load_timeout=s.ocr_autoload_load_timeout_seconds,
            verify_timeout=s.probe_timeout_seconds)
        if result.outcome == "loaded":
            gone = int((self._clock() - (self._missing_since or self._clock())) // 60)
            self._missing_since = None
            self._watch = replace(self._watch, state="present", pid=result.pid, pinned=result.pinned,
                                  missing_since=None, waiting="")
            self._ocr_absent = False
            self.resume_ocr()
            pin_note = "已釘選" if result.pinned else f"沒釘住（{result.detail}）"
            logger.warning("讀字模型 %s 自己載回了：%.1f 秒、讀了一張小圖、%s（行程 %s）", model, result.seconds, pin_note,
                           result.pid)
            owner_alerts.inform(ALERT_KIND, "ocr", f"讀字模型 {model} 不見了約 {gone} 分鐘，bot 已自己載回"
                                                   f"（{result.seconds:.1f} 秒、讀了一張小圖、{pin_note}），讀圖改回由它讀。")
            return
        if result.outcome == "failed":
            self._watch = replace(self._watch, stopped=result.detail, waiting="")
            wiped = (f"載入失敗後 {'、'.join(result.vanished)} 也不見了：Lemonade 可能清空了全部模型。"
                     "主模型與向量模型會被下一個請求叫回來，其他的請你看一下。") if result.vanished else ""
            logger.error("讀字模型 %s 自己載回失敗（%s）%s；自動載入停到群主按重測", model, result.detail,
                         f"，跟著不見的：{list(result.vanished)}" if result.vanished else "")
            owner_alerts.emit(ALERT_KIND, "ocr", f"讀字模型 {model} 不見了，bot 試著自己載回但失敗（{result.detail}）。"
                                                 f"{wiped}自動載入先停用、不再試；請看 Lemonade 的 log，修好後按「重新偵測」。")
            return
        # present：別人剛載回來（下一分鐘會看到）；busy、blocked：下一分鐘再看
        logger.info("讀字模型 %s 這次沒載（%s：%s）", model, result.outcome, result.detail)
        self._watch = replace(self._watch, waiting="" if result.outcome == "present" else result.detail)

    def _ocr_failed(self, model: str, exc: BaseException) -> None:
        wait = self.settings.ocr_retry_seconds
        self._ocr_down_until = self._clock() + wait
        reason = backend_message(exc) or type(exc).__name__
        logger.warning("讀字模型 %s 出錯（%s），%d 分鐘內讀圖改由主模型自己看", model, reason, wait // 60)
        owner_alerts.emit(ALERT_KIND, "ocr", f"讀字模型 {model} 出錯（{reason}），接下來 {int(wait // 60)} 分鐘讀圖改由主模型自己看。",
                          severity="warning")

    # ---------- 讀一張圖 ----------

    async def read(self, data: bytes, *, ocr_model: Optional[str], trace: str) -> ImageReading:
        s = self.settings
        deadline = self._clock() + s.image_max_seconds
        decoded = await asyncio.to_thread(partial(decode, max_pixels=s.max_image_pixels), data)
        if decoded.image is None:
            status, reason = _DECODE_PROBLEMS[decoded.problem]
            detail: dict[str, Any] = {"reason": reason}
            if decoded.problem == "too_big":
                detail["limit"] = s.max_image_pixels      # 上限放寬之後，上層照這個判斷要不要重讀
            return ImageReading("", NONE, "", status, detail)
        image = decoded.image
        width, height = image.size
        if min(width, height) < s.min_side or width * height < s.min_pixels:
            return ImageReading("", NONE, "", "skipped", {"reason": "太小", "size": [width, height]})
        rules = SliceRules(whole_max_pixels=s.whole_max_pixels, one_screen_ratio=s.one_screen_ratio,
                           slice_target_pixels=s.slice_target_pixels, max_pieces=s.max_pieces,
                           screen_scale=s.screen_scale, tile_pixels=s.tile_pixels)
        detail = {"size": [width, height]}

        text: Optional[str] = None
        engine, model = VISION, self._llm.resolve_request_model()
        # 呼叫端在讀之前問過 available_ocr，但同一篇的前一張可能剛讓讀字模型出錯：停用期間不再試，免得每張都等到逾時
        if ocr_model and not self.ocr_paused():
            try:
                text = await self._read_with_ocr(image, rules, data, ocr_model, trace, detail, deadline)
                engine, model = OCR, ocr_model
            except _OcrFailed as failed:
                if failed.retired:
                    logger.info("讀字模型 %s 剛換下來、請求沒送出，這張由主模型看（%s）", ocr_model, trace)
                    detail["ocr_retired"] = True
                else:
                    self._ocr_failed(ocr_model, failed.__cause__ or failed)
                detail["ocr_error"] = type(failed.__cause__ or failed).__name__
                if any(part.strip() for part in failed.texts):
                    # 前面幾塊已經讀到了：照用、標成沒讀完（下次整張重讀），不丟掉再請主模型從頭讀
                    text = "\n\n".join(part.strip() for part in failed.texts if part.strip())
                    engine, model = OCR, ocr_model
                    detail.update(not_all_read=True, incomplete=True)
                elif self._clock() >= deadline:
                    raise ImageReadError("讀字模型出錯，這張的時間也到了") from failed
        if text is None:
            text = await self._read_with_vision(image, replace(rules, screen_scale=1.0), model, trace, detail)

        text = traditional_glyphs(_clean(text))
        if not text:
            return ImageReading("", engine, model, "empty", detail)
        if len(text) < s.sparse_text_chars and width * height >= s.sparse_min_pixels:
            detail["mostly_graphic"] = True
        return ImageReading(text, engine, model, "ok", detail)

    # ---------- 讀字模型（可再由主模型分段） ----------

    async def _read_with_ocr(self, image, rules: SliceRules, data: bytes, ocr_model: str, trace: str,
                             detail: dict[str, Any], deadline: float) -> str:
        plan = await asyncio.to_thread(plan_slices, image, rules)
        _note_plan(plan, detail)
        texts, cut_short, out_of_time = await self._ocr_pieces(image, plan.pieces, ocr_model, trace, deadline)
        if cut_short and len(plan.pieces) == 1 and self._clock() < deadline:
            halves = await asyncio.to_thread(partial(plan_halves, scale=plan.pieces[0].scale), image, rules)
            texts, cut_short, out_of_time = await self._ocr_pieces(image, halves.pieces, ocr_model, trace, deadline)
            detail.update(pieces=len(halves.pieces), hard_cuts=halves.hard_cuts, split_again=True)
        if out_of_time:
            detail.update(not_all_read=True, out_of_time=True, incomplete=True)
        raw = "\n\n".join(part.strip() for part in texts if part.strip())
        if cut_short:
            if not raw:
                # 寫到長度上限卻一個字都沒有：多半是在格子上一直重複空白或亂碼，不是圖上沒有字
                raise ImageReadError("讀字模型寫到長度上限，卻沒有讀到字")
            detail["cut_short"] = True
        if not raw:
            return ""
        if not self.settings.organize:
            detail["organized"] = False
            return raw
        return await self._organize(raw, data, trace, detail)

    async def _ocr_pieces(self, image, pieces: tuple[Slice, ...], ocr_model: str, trace: str,
                          deadline: float) -> tuple[list[str], bool, bool]:
        """每一塊各讀一次 →（每塊的文字, 有沒有哪一塊寫到長度上限, 是不是時間到了沒讀完）。
        第一塊一定讀；之後每一塊開始前看這張圖的時間（`deadline`）到了沒。"""
        s = self.settings
        texts: list[str] = []
        cut_short = False
        for index, piece in enumerate(pieces):
            if index and self._clock() >= deadline:
                return texts, cut_short, True
            jpeg = await asyncio.to_thread(render, image, piece)
            budget = s.ocr_context_tokens - math.ceil(piece.scaled_pixels(image.width) / s.ocr_pixels_per_token) \
                - _PROMPT_OVERHEAD_TOKENS
            if budget < s.ocr_min_output_tokens and len(pieces) == 1:
                return [], True, False          # 整張給放不下：直接改分兩塊，不白讀一次
            content = [
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")}},
                {"type": "text", "text": s.ocr_prompt},
            ]
            try:
                reply = await self._llm.chat_raw(
                    model=ocr_model, messages=[{"role": "user", "content": content}], think=False, temperature=0.0,
                    max_tokens=max(256, budget), timeout=s.ocr_timeout_seconds, trace_id=f"{trace}-ocr{index}",
                    allow_empty=True, self_heal=False,
                )
            except _MODEL_ERRORS as exc:
                if is_disconnected(exc):
                    raise           # 整個後端連不上：不是讀字模型的問題，不停用它；主模型一樣連不上，交給上層停手
                if isinstance(exc, LlmAPIError) and exc.kind == "model_swap":
                    # 排隊時選的讀字模型被設定檔換下來了（主控台清空或換了讀字模型）：請求沒送出，讀字模型沒壞
                    raise _OcrFailed(str(exc), texts, retired=True) from exc
                if isinstance(exc, LlmAPIError) and exc.kind == "length":
                    # 寫到長度上限、一個字都沒寫出來（輸出被後端整段當成思考、或只吐空白）：和結尾帶截斷註記的一樣，
                    # 是這一塊寫不完，不是讀字模型壞了；交給「分兩塊重讀、還是沒字就算這張的問題」
                    cut_short = True
                    texts.append("")
                    continue
                if _rejected_request(exc):
                    # 4xx：這一塊的請求本身被拒（太大、格式），讀字模型沒壞；記在這張圖上
                    raise ImageReadError(f"讀字模型不收這張圖（{backend_message(exc) or exc}）"[:200]) from exc
                raise _OcrFailed(str(exc), texts) from exc
            if reply.endswith(TRUNCATED_NOTE):
                cut_short = True
                reply = reply[: -len(TRUNCATED_NOTE)]
            texts.append(_tidy_piece(reply))
        return texts, cut_short, False

    async def _organize(self, raw: str, data: bytes, trace: str, detail: dict[str, Any]) -> str:
        """設定 `organize` 開著時，每張讀完都請主模型分段；做不到就回原文。"""
        organized = await self.organize(raw, data, trace=trace)
        if organized is None:
            detail["organized"] = False
            return raw
        return organized

    async def organize(self, raw: str, data: bytes, *, trace: str) -> Optional[str]:
        """主模型對照縮圖把讀字模型讀出來的字分段（哪些字屬於同一區、這一區是誰的）。
        提示詞檔讀不到、縮圖做不出來、主模型出錯都回 None：呼叫端照用原文，沒分段也比沒有好。"""
        s = self.settings
        template = hot_files.read_text(s.organize_prompt_path, label="讀圖整理的提示詞")
        small = await asyncio.to_thread(partial(fit_for_vision, formats=DOWNLOAD_FORMATS), data)
        if "{ocr}" not in template or not small:
            return None
        try:
            reply = await self._llm.chat_raw(
                model=self._llm.resolve_request_model(),
                messages=[{"role": "user", "content": template.replace("{ocr}", raw),
                           "images": [base64.b64encode(small).decode("ascii")]}],
                think=False, temperature=0.0, max_tokens=s.organize_max_tokens, timeout=s.organize_timeout_seconds,
                trace_id=f"{trace}-org",
            )
        except _MODEL_ERRORS as exc:
            logger.warning("讀圖：主模型分段失敗（%s），照用讀字模型的原文", backend_message(exc) or type(exc).__name__)
            return None
        reply = traditional_glyphs(_clean(reply))
        return reply or None

    # ---------- 主模型自己看圖 ----------

    async def _read_with_vision(self, image, rules: SliceRules, model: str, trace: str, detail: dict[str, Any]) -> str:
        """主模型自己看圖：不放大（照 `rules`，呼叫端給 `screen_scale=1`），最多看 `vision_max_pieces` 塊。
        什麼都沒寫算圖上沒有字（和讀字模型一樣），不當成出錯：當成出錯的話，沒字的圖每次都要重讀。"""
        s = self.settings
        plan = await asyncio.to_thread(plan_slices, image, rules)
        _note_plan(plan, detail)
        pieces = plan.pieces[: s.vision_max_pieces]
        if len(pieces) < len(plan.pieces):
            detail["not_all_read"] = True
        images = [base64.b64encode(await asyncio.to_thread(render, image, piece)).decode("ascii") for piece in pieces]
        prompt = hot_files.read_text(s.self_read_prompt_path, label="主模型看圖的提示詞").strip() or _DEFAULT_SELF_PROMPT
        reply = await self._llm.chat_raw(
            model=model, messages=[{"role": "user", "content": prompt, "images": images}], think=False, temperature=0.0,
            max_tokens=s.organize_max_tokens, timeout=s.organize_timeout_seconds, trace_id=f"{trace}-vis",
            allow_empty=True,
        )
        if reply.rstrip().endswith(TRUNCATED_NOTE) and reply.replace(TRUNCATED_NOTE, "").strip():
            detail["cut_short"] = True
        return reply


def _rejected_request(exc: BaseException) -> bool:
    """後端回 4xx：這筆請求本身被拒（圖太大、格式不對），不是模型壞了。"""
    return isinstance(exc, LlmAPIError) and exc.status is not None and 400 <= exc.status < 500


def ocr_probe_messages(settings: AskAIImageReadSettings) -> list[dict[str, Any]]:
    """讓讀字模型讀一張很小的白圖的請求（重測、載回後確認都用）。模組層級：模型常駐載回讀字模型時要確認同一件事，
    不必為了它建讀圖核心。同步（解碼小圖），async 呼叫端丟執行緒。"""
    tiny = _tiny_jpeg()
    content = [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(tiny).decode("ascii")}},
               {"type": "text", "text": settings.ocr_prompt}]
    return [{"role": "user", "content": content}]


def _tiny_jpeg() -> bytes:
    """重測用的小白圖。"""
    out = BytesIO()
    Image.new("RGB", (64, 64), "white").save(out, format="JPEG")
    return out.getvalue()


def _tidy_piece(reply: str) -> str:
    """讀字模型一塊的輸出：拿掉程式碼框那幾行；只有一句英文說沒有字的，當成沒有字。"""
    text = "\n".join(line for line in reply.splitlines() if not _FENCE_LINE.match(line)).strip()
    return "" if _NO_TEXT_SENTENCE.match(text) else text


def _note_plan(plan: SlicePlan, detail: dict[str, Any]) -> None:
    """把這次怎麼切記進細節（讀字模型失敗改由主模型讀時，以後者為準）。"""
    detail.update(pieces=len(plan.pieces), hard_cuts=plan.hard_cuts)
    if plan.truncated:
        detail["not_all_read"] = True


def _clean(text: str) -> str:
    """去掉長度上限的註記與「圖上沒有文字」那一句，圈號的排版語法換回圈號。"""
    text = (text or "").strip()
    if text.endswith(TRUNCATED_NOTE):
        text = text[: -len(TRUNCATED_NOTE)].rstrip()
    if text.replace(NO_TEXT, "").strip() == "":
        return ""
    return _CIRCLED_MARKUP.sub(_circled, text)


def _circled(match: re.Match[str]) -> str:
    number = int(match.group(1))
    return _CIRCLED[number - 1] if 1 <= number <= len(_CIRCLED) else match.group(0)
