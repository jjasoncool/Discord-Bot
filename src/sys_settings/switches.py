"""功能開關：值放 `settings/switches.json`（使用者手改，改了下一次用到就生效、不用重啟），名稱、預設與允許的值定義在這裡。

**為什麼另開一個檔**：開關原本散在 config.json、sys_settings、環境變數、各種 runtime
檔，改了有的要重啟、有的要重建容器。開關集中一處、不做 Discord 指令，需要時直接改檔。不放進 config.json：那份
會被 Discord 存設定整份寫回，常切換的開關放進去容易被蓋掉。
- 細項參數（逾時、張數、門檻）仍在各自的 sys_settings 類別，重啟可接受。
- 之後改到哪個功能，就把它的開關搬進來（守衛擋新的開關放到別處）；還沒搬的列在 `test_shared_conventions` 的 `_LEGACY_SWITCH_FIELDS`。

**值寫錯時**：那一項記 warning 並用預設（其他項照用）；不認得的名稱也記 warning（多半是打錯字）；整份不是合法
JSON 時全部用預設並明講。檔案內以 `_` 開頭的 key 是說明文字，不會被當成開關：每個開關上面放一個
「_名稱 可以填」列出可填的值和意思（手改時不用回來翻程式），新增開關時一併加上。只在檔案修改後檢查一次、
檔案不見只記一次，不會每則訊息都洗 log。**任何寫錯都不會讓 bot 起不來**（啟動測試不驗這個檔）。
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from sys_settings.llm_settings import ReasoningEffort
from sys_settings.paths import SETTINGS_DIR
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, TypeAdapter, ValidationError

logger = logging.getLogger(__name__)

#: 檔案不見的警告記過了沒（檔案回來就重置），避免每則訊息都記一次
_missing_warned = False

#: services/、sys_settings/ 都在 src/ 底下；開關檔跟 config.json 一樣是使用者會手改的設定
SWITCHES_PATH = SETTINGS_DIR / "switches.json"


class Switches(BaseModel):
    """每個開關一個欄位，預設值要選「關掉也安全」的那邊。"""

    model_config = ConfigDict(frozen=True)

    #: Telegram 轉發的 LLM 過濾（services.relay.telegram_filter）：off＝不判；dry_run＝判斷、寫 log、照常送主頻道；
    #: on＝判成垃圾的送進主頻道底下的「垃圾訊息」thread。開著（dry_run／on）時轉發一次只處理一則
    telegram_filter_mode: Literal["off", "dry_run", "on"] = "off"
    #: 插話頻道被點名、模型判斷是惡意辱罵（輸出 [INSULT]，llm.ambient.ambient_insult）：on＝按一個嘲諷表情、記下這個人，
    #: 之後幾天不主動接他的話；off＝不按、不記（標記照樣不送出去，等於不回）
    ambient_insult_mode: Literal["off", "on"] = "off"
    #: 情報搜尋（services.search，MCP 的 search 工具）加上向量（語意）搜尋：on＝關鍵字與向量的名次用 RRF 合併；
    #: off＝只用關鍵字。向量那邊壞掉時本來就會自動退回關鍵字；off 用在不想讓搜尋多打一次 embedding 的時候
    search_vector_mode: Literal["off", "on"] = "off"
    #: 情報搜尋的重新排序（reranker 把問題和每篇候選一起讀、重新打分）：on＝前幾十篇重排（llm_runtime_config.json
    #: 要設 rerank_model）；off＝不重排。reranker 壞掉、GPU 等太久時會自動照原本的順序
    search_rerank_mode: Literal["off", "on"] = "off"
    #: /askai 查遊戲情報（官網公告、官方 FB、PTT、巴哈；llm.retrievers.intel 連 search-mcp）：on＝讓模型自己決定要不要
    #: 先查、查什麼再回答；off＝跟原本一樣直接回答。search-mcp 沒開時本來就會自動不查
    askai_intel_search_mode: Literal["off", "on"] = "off"
    #: /askai 的網路搜尋（SearXNG，llm.retrievers.web）：keyword＝問題裡有時事類關鍵字就先查好、塞進 prompt（舊做法）；
    #: tool＝做成工具，由模型和遊戲情報一起決定查哪邊（兩邊不會同時塞資料）；off＝不查。預設照舊做法
    askai_web_search_mode: Literal["off", "keyword", "tool"] = "keyword"
    #: /askai 挑「相關」聊天訊息時的重排（和情報搜尋同一個 reranker）：on＝融合名次前 30 則連問題一起讀、重新打分，
    #: 每題多等一次 GPU（約 1～2 秒）；off＝照關鍵字＋向量融合的名次。reranker 壞掉、GPU 等太久時自動照原本的名次
    askai_rerank_mode: Literal["off", "on"] = "off"
    #: /askai 的聊天紀錄搜尋工具（llm.retrievers.chat_search）：on＝模型問到「誰說過／誰常說／之前有人提過」時自己決定查
    #: 發問者看得到的頻道、所有時間的聊天紀錄（字面計數或語意），結果標頻道、名字、時間；off＝不給這個工具（只看頻道最近 100 則）
    askai_chat_search_mode: Literal["off", "on"] = "off"
    #: Claude（線上模型）總開關：off＝所有送 Claude 的請求在送出前擋下（`claude_off`），各功能退回本地模型；on＝照各功能的開關
    claude_mode: Literal["off", "on"] = "off"
    #: 乾爹與夜間共用總開關，夜間還須另外選擇供應商
    openai_mode: Literal["off", "on"] = "off"
    knowledge_provider: Literal["claude", "openai"] = "claude"
    #: 兩家共用既有付費網搜開關。免費搜尋故障才備援，每家各自計次。record 只記錄、不發送。
    claude_web_fallback_mode: Literal["off", "record", "on"] = "off"
    #: 一般的網路搜尋在 SearXNG 查不到（0 筆）或壞掉時，改請無頭瀏覽器開搜尋引擎的結果頁（search-mcp 的
    #: `llm.retrievers.web.browser_search`；不花錢，排在付費網搜備援前面）：off＝不用；on＝用（次數、間隔、停用在
    #: `BrowserSearchSettings`）
    web_browser_fallback_mode: Literal["off", "on"] = "off"
    #: /askai 的「高階」選項（線上模型，乾爹專屬）：off＝選了也用本地模型回答、最後說一句暫停中；on＝乾爹選了就用該線上模型，
    #: 花費記在那位乾爹（要所選供應商的開關也開著）
    askai_premium_mode: Literal["off", "on"] = "off"
    #: 乾爹串（AI 私聊第一階段，`llm.sponsor.thread_chat`）：off＝串裡講話只回一句暫停中、面板不開新串；on＝照常
    #: （要所選供應商的開關也開著才用線上模型，不然由本地接手）
    sponsor_chat_mode: Literal["off", "on"] = "off"
    #: Claude 做檔（services.claude_documents；乾爹串與 /askai 高階）：on＝乾爹明講要 Word、PDF、簡報或 Excel 時，她把整理好的內容
    #: 交給 Claude 做成檔另外貼出來（乾爹串貼在串裡；/askai 回覆在公開的回答底下、花費只給本人看），錢另算、記在那位乾爹；
    #: off＝不給做檔工具。要 claude_mode 也開著；乾爹串要 sponsor_chat_mode，/askai 要 askai_premium_mode 開著、
    #: llm_runtime_config.json 的 claude.documents.askai_premium 有格式
    claude_document_mode: Literal["off", "on"] = "off"
    #: 交辦研究（`llm.sponsor.research`，乾爹在串裡用 /research 下單、Hermes 跑）：off＝不收單（排著的照跑）；on＝收單
    #: （要 claude_mode 也開著）
    sponsor_research_mode: Literal["off", "on"] = "off"
    #: 白天把夜間資料庫的可信條目帶進插話、/askai、乾爹串（`llm.ambient.ambient_knowledge`）：off＝不帶；on＝訊息本文
    #: 出現資料庫的詞就帶它的解釋，/askai 另外帶時間軸
    knowledge_inject_mode: Literal["off", "on"] = "off"
    #: 夜間資料庫的收集與查證（`llm.ambient.ambient_knowledge`、早晚兩輪的 Hermes 工作）：off＝不收候選、不跑；
    #: dry_run＝白天收候選寫進資料庫（待確認、不發布），早晚照跑、查證，但解釋與升級只記在執行紀錄、不寫進詞義；
    #: on＝查證通過的自動升可信（照跑不寫要先做完 `KnowledgeJobSettings.dry_run_nights_before_on` 晚，
    #: 不到之前開成 on 也照樣只記不寫）
    knowledge_mode: Literal["off", "dry_run", "on"] = "off"
    #: 夜間資料庫的本地補寫（04:00 維護的最後一步）：晚上那輪連不上線上模型或 Hermes、或今天的錢不夠一批時，由本地模型
    #: 替幾個候選寫草稿；off＝不補；on＝補（一律待確認，等線上模型重查、佐證通過才升；knowledge_mode 是 dry_run 時只記在
    #: 執行紀錄）。要 claude_mode 也開著：線上模型是群主關的就不補
    knowledge_local_draft_mode: Literal["off", "on"] = "off"
    #: 線上完成新詞查證後，本地模型獨立試答同一批樣本。只存比較紀錄，故障補寫優先。
    knowledge_local_compare_mode: Literal["off", "on"] = "off"
    #: /askai 讀文章裡的圖（llm.retrievers.images）：on＝讀全文時把那篇圖上的字一起交給模型（讀過的會記住）；
    #: 有設讀字模型（llm_runtime_config.json 的 ocr_model）而且它已經載入時由它讀，否則附上讀過的字、沒讀過的
    #: 由主模型決定要不要自己看圖；off＝不讀圖
    askai_image_read_mode: Literal["off", "on"] = "off"
    #: 聊天向量庫補寫（llm.storage.chat_index_backfill）：raw 備份有、聊天向量庫沒有的訊息（多半是停機前還在記憶體裡、
    #: 沒來得及寫的）定期補寫。off＝不查；dry_run＝查、記 log（幾則、會排幾則），不寫；on＝排進聊天記憶的寫入佇列。
    #: 預設 dry_run：只讀不寫，跟 off 一樣安全，又能先從 log 看到要補多少再決定切到 on
    chat_index_backfill_mode: Literal["off", "dry_run", "on"] = "dry_run"
    #: 插話上網查（llm.ambient.ambient_search）：琇紫判斷要不要插話的同一次生成裡，可以先查一次遊戲情報或網路。
    #: on＝真的查、結果交給她（網路查詢先過名字與識別碼檢查，再經 SearXNG 出去；遊戲情報只到本機 search-mcp）；
    #: dry_run＝記錄模式：工具照宣告、名字檢查照做、額度照扣，但不出網、不給她結果，只記下她想查什麼；
    #: off＝不給工具，system 段跟原本一樣（user 段照樣帶今天日期）
    ambient_search_mode: Literal["off", "dry_run", "on"] = "off"
    #: 插話的查詢工具多一個「查這個頻道的聊天紀錄」（llm.retrievers.chat_search 鎖在插話所在的頻道）：群裡自己的梗、
    #: 外號、誰說過什麼。只查本機、不出網；和上面那組共用每次一次與每天的額度，所以 ambient_search_mode 是 off 時沒有作用，
    #: dry_run 時一樣只記不查。on 之後工具宣告多一個，第一次插話整段提示詞重讀一次
    ambient_chat_search_mode: Literal["off", "on"] = "off"
    #: 插話的語氣參考句從哪來（llm.ambient.ambient_style_lines）：off＝照舊撈被讚過的舊插話（style_refs）；
    #: on＝每次從預設句庫與學到的句子抽幾句放 user 段。要和新人格的提示詞一起切，舊人格配新句庫會兩邊打架
    ambient_seed_lines_mode: Literal["off", "on"] = "off"
    #: 插話的思考強度（主模型模板的 reasoning_effort）：default＝照 llm_runtime_config.json 頂層的 reasoning_effort，
    #: 沒設就不帶、用模型模板自己的預設；xhigh／high／medium／low 由強到弱。每顆模型只收其中幾個：送出前照設定檔的
    #: `reasoning_efforts` 換成那顆收的，不收就往下找（`llm_settings.fit_reasoning_effort`），所以填了這顆不收的值不會讓
    #: 插話失敗。只影響插話。改了第一次要整段重讀提示詞
    ambient_reasoning_effort: Literal["default"] | ReasoningEffort = "default"
    #: 自發插話的思考預算（llm.ambient.ambient_reply）：思考寫到這麼多個 token 時，後端插一句「時間到了」並結束思考，
    #: 在同一個請求裡接著寫回答，不會想到撞上輸出上限或逾時。off＝不設；正整數＝token 數。被 @、接續不帶；
    #: 關著思考、後端不是 llama.cpp（Lemonade）時也不帶。被切的那段思考沒想完：重播插話紀錄時，被切的輪次比較常開口、
    #: 回答比較常夾簡體字與英文，所以預設關著；上限與時限已經擋住逾時，帶圖的輪次還常逾時再考慮開
    ambient_reasoning_budget: Literal["off"] | Annotated[StrictInt, Field(gt=0)] = "off"
    #: 插話（llm.ambient.ambient_reply、插話記憶的抽取）：off＝暫停，不叫模型：被 @、自發都不回，插話記憶不抽取
    #: （訊息照樣收進記憶緩衝），不算失敗、不通知群主，狀態面板標黃；on＝照常。要把顯示卡空給別的工作（實測、評估）時關
    ambient_reply_mode: Literal["off", "on"] = "on"
    #: 自發插話送出前，看她句首、句尾叫的群友是不是她要掛的那則的發話者（llm.ambient.ambient_reply._check_target）：
    #: on＝不是就改掛那個人在聊天紀錄裡最新的一則；dry_run＝只在 log 記「會改掛到哪」；off＝不看
    ambient_target_check_mode: Literal["off", "dry_run", "on"] = "dry_run"
    #: 聊天向量索引用哪種形狀（sys_settings.pgvector_settings.CHAT_INDEX_PROFILES；查詢的排序表達式要和資料庫裡的索引一致）：
    #: full＝整欄 1024 維、32 位元（索引約 2.2 GB）；halfvec512＝前 512 維、16 位元（約 0.5 GB，8 GB 主機才放得進快取）。
    #: 切之前先把對應的索引建好（建法在交接檔）；對不上只是退回全表掃描變慢，不會錯
    chat_vector_index: Literal["full", "halfvec512"] = "full"
    #: 商品市集的上線銜接（services.community.market_transition）：on＝上線前的【定金】商品還沒改成定金＋尾款時，
    #: 先不接新訂單、不能下架、上面的舊交易不能照舊流程做完，管理面板有「💰 改成定金＋尾款」；off＝照一般規則。
    #: 那幾篇都改好之後再關（關掉不影響其他商品），確認沒問題後連程式一起刪掉
    market_transition: Literal["off", "on"] = "on"
    #: 說出群友偷刪了什麼（llm.storage.deleted_and_edited）：on＝被點名的插話與 /askai 帶上這個頻道最近 24 小時
    #: 作者自己刪掉的訊息與前後文，有人問才講、看前後文判斷要不要講；off＝不帶，琇紫看不到被刪的訊息
    deleted_messages_mode: Literal["off", "on"] = "off"
    #: 改過的訊息附原文（llm.storage.deleted_and_edited）：on＝插話看到的近況裡，改過的那行後面附「（改過，原本打：…）」，
    #: 改前改後有好笑的反差她才拿來虧；off＝只看到改過的版本
    edit_notes_mode: Literal["off", "on"] = "off"


def _parse(raw: str) -> Switches:
    try:
        data = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError as exc:
        logger.warning("功能開關檔不是合法的 JSON（%s），全部開關用預設（Telegram 過濾＝off）：%s", exc, SWITCHES_PATH)
        return Switches()
    if not isinstance(data, dict):
        logger.warning("功能開關檔最外層不是 JSON 物件，全部用預設：%s", SWITCHES_PATH)
        return Switches()
    fields = Switches.model_fields
    values = {}
    for key, value in data.items():
        if key.startswith("_"):
            continue
        if key not in fields:
            logger.warning("功能開關檔有不認得的名稱 %r（打錯字？），忽略：%s", key, SWITCHES_PATH)
            continue
        try:
            values[key] = TypeAdapter(fields[key].annotation).validate_python(value)
        except ValidationError:
            logger.warning("功能開關 %s 的值 %r 不合法，用預設 %r：%s", key, value, fields[key].default, SWITCHES_PATH)
    return Switches(**values)


def web_fallback_provider(sw: Switches | None = None) -> str | None:
    """付費網搜跟著總開關切換。帳務錯誤、餘額不足、連線失敗都不能讓請求自動換家。"""
    sw = sw or current()
    if getattr(sw, "claude_web_fallback_mode", "off") == "off":
        return None
    if getattr(sw, "claude_mode", "off") == "on":
        return "claude"
    # 壞值會退回預設 off，不能當成群主明確關掉了 Claude。
    if isinstance(sw, Switches) and "claude_mode" not in sw.model_fields_set:
        return None
    if getattr(sw, "claude_mode", None) == "off" and getattr(sw, "openai_mode", "off") == "on":
        return "openai"
    return None


def ambient_reasoning_effort(sw: Switches | None = None) -> str | None:
    """插話的請求要帶的思考強度：開關 `ambient_reasoning_effort` 是 default 就不指定（照設定檔頂層的 `reasoning_effort`，
    也沒設就是模型模板的預設），其他照原值。插話送請求與主控台換主模型時驗「插話的強度新模型收不收」都叫這裡，
    規則改了兩邊一起變。"""
    effort = (sw or current()).ambient_reasoning_effort
    return None if effort == "default" else effort


def ambient_paused(sw: Switches | None = None) -> bool:
    """插話暫停中（`ambient_reply_mode` 是 off）：插話的回覆、狀態與插話記憶的抽取都照這裡。"""
    return (sw or current()).ambient_reply_mode == "off"


def ambient_reasoning_budget(sw: Switches | None = None) -> int | None:
    """自發插話的請求要帶的思考預算：off＝不帶（None），其他照原值。"""
    budget = (sw or current()).ambient_reasoning_budget
    return None if budget == "off" else budget


def current() -> Switches:
    """目前的開關（檔案改了才重新解析）；沒有檔案或讀不到時全部用預設。"""
    global _missing_warned
    # 用到時才匯入：sys_settings 要能被 llm 底下的模組匯入（之後搬開關時），在模組層匯入 llm 會互相匯入
    from utils import hot_files

    value = hot_files.read_parsed(SWITCHES_PATH, parse=_parse, label="功能開關", missing_ok=True)
    if isinstance(value, Switches):
        _missing_warned = False
        return value
    if not _missing_warned:
        _missing_warned = True
        logger.warning("找不到功能開關檔（或讀不到），全部開關用預設（Telegram 過濾＝off）：%s", SWITCHES_PATH)
    return Switches()
