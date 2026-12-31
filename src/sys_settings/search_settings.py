"""情報搜尋（官網公告、官方 FB、PTT、巴哈）與 search-mcp 給 Hermes 的工具（網路搜尋、讀網頁）的設定，另放網搜的瀏覽器備援
（`BrowserSearchSettings`）。

搜尋本體在 `services/search/`，MCP 殼在 `llm/mcp_server.py`，瀏覽器備援在 `llm/retrievers/web/browser_search.py`；
都讀這一份。
"""
from __future__ import annotations

from datetime import time
from pathlib import Path
from typing import Literal, Optional

from pydantic_settings import BaseSettings, SettingsConfigDict

from sys_settings.paths import ARTICLES_DB


#: search-mcp 的網路搜尋工具名稱：宣告給 Hermes 的模型；bot 自己的網搜（本地模型看到的是 bot 宣告的 web_search）去查那
#: 一步也叫它。不叫 web_search：讀 search-mcp 的工具清單時照這個名字濾掉，兩個同名會撞
INTERNET_SEARCH_TOOL = "internet_search"
#: search-mcp 給 Hermes 的讀網頁工具名稱（交辦研究、夜間工作讀搜到的網頁全文）
READ_WEBPAGE_TOOL = "read_webpage"
#: 情報搜尋只用這個 MCP 標記降低排隊順位，不放在模型能填的工具參數裡。
SEARCH_PRIORITY_META = "discord-bot/search-priority"
#: bot 呼叫 `internet_search` 時放在 MCP `_meta` 裡的標記：bot 自己的網搜（插話、/askai、夜間、狀態面板）帶它，
#: search-mcp 驗過上面的憑證才照路由查、不做名字檢查（bot 送出前做過）、回完整的結果。值是字典：`route`
#: （categories、time_range、language、engines）、`ticket`（SearXNG 壞掉時 Claude 網搜備援記帳用的號碼牌，沒有就
#: 不備援）、`fallback`、`reset_blocked`（先清引擎的暫避表）、`at`（送出的時刻，unix 秒）、`proof`（用 bot 與
#: search-mcp 共用的 `NOTIFY_SEARCH_RELAY_KEY` 對查詢字與上面幾欄算的 HMAC）。認不認這個標記只看憑證與時刻：
#: `_meta` 是任何連得到 search-mcp 的客戶端都帶得了的，不是邊界。另有 `browser`（查不到時要不要走瀏覽器備援，
#: 也簽進憑證）
WEB_CALL_META = "discord-bot/web-search"
#: 標記上送出的時刻跟 search-mcp 的時鐘最多差幾秒，超過就不收：看得到完整請求的人（例：把 MCP 套件的 logger 開到
#: DEBUG 的 log）沒辦法隔一陣子再原樣重送。bot 與 search-mcp 在同一台主機、共用時鐘，請求從組好到被驗只隔連線的
#: 時間（毫秒）；留一分鐘是給機器很忙、連線排隊時的餘裕
WEB_CALL_MAX_AGE_SECONDS = 60
#: 另一種 bot 的號碼牌欄位（值是一個字串）：兩邊的程式版本不一樣、bot 還帶著它時，search-mcp 認得出來並回錯。
#: 不認的話那個請求會被當成 Hermes 的：重查一次 SearXNG、備援照 Hermes 的方式認工作記帳
WEB_TICKET_META = "discord-bot/web-ticket"


class SearchSettings(BaseSettings):
    #: scraper 的資料庫；只用唯讀方式開（`sys_settings.paths.sqlite_readonly_uri`）
    articles_db_path: Path = ARTICLES_DB
    #: 搜尋索引：從 articles.db 建出來的衍生資料，刪掉會自動重建，不算使用者資料。
    #: 容器內固定在 `/search_data`（主機端是 repo 的 `cache/search-mcp/`，docker-compose 只掛給 search-mcp），不放 src/：
    #: 幾百 MB 的衍生資料不該跟程式碼混在一起。路徑放在根目錄那一層，沒掛這個資料夾的容器用到時會直接失敗，不會悄悄另建一份
    index_path: Path = Path("/search_data/search_index.db")

    #: 每種來源最多回幾筆，避免論壇的量把官方公告淹掉
    per_source_limit: int = 5
    #: 一次搜尋最多回幾筆（各來源加總）
    max_limit: int = 20
    #: 每段候選（全詞、模糊、短詞）最多撈幾筆再排序
    candidate_pool: int = 300
    #: 搜尋結果附的摘要長度（字）
    snippet_chars: int = 160
    #: 讀全文時每頁的字數。不能超過 bot 給模型的全文上限（AskAIIntelSettings.fetch_max_chars）：否則 bot 截掉的
    #: 每頁後段，翻頁也讀不到。模型幾乎不翻第二頁，一頁要放得下大多數官方公告的整篇
    fetch_page_chars: int = 6000
    #: 兩次增量同步的最短間隔（秒）；連續搜尋時不必每次都掃一遍 scraper 的資料庫
    sync_min_interval_seconds: float = 60.0

    # ---------- 讀網頁（Hermes 的 read_webpage）----------
    #: 內文最多給幾個字，多的截掉並標 truncated。每多讀一頁，之後每一輪對話都要帶著它，研究與夜間工作的預算照它算
    webpage_max_chars: int = 6000
    #: 最多讀幾個位元組（超過就只讀前面這段再抽文字：網頁的內文多半在前面，整頁幾 MB 的多是腳本與樣式）
    webpage_max_bytes: int = 3_000_000
    #: 整次（含轉址）最多等幾秒、兩段資料之間最多等幾秒
    webpage_timeout_seconds: float = 20.0
    webpage_read_timeout_seconds: float = 10.0
    #: 網址裡有群友名字或識別碼時（`member_names.url_names_member`）：record＝照讀、記一行 log（先看一陣子會擋掉哪些網址）；
    #: block＝不讀。和 /askai 查詢字的 `AskAIWebSettings.name_check` 分開：網址和查詢字誤中的樣子不同，各自決定
    webpage_name_check: Literal["record", "block"] = "record"
    #: 維基百科、萌娘百科、Fandom 改讀它們的 API 時，識別字串裡的聯絡網址：Wikimedia 要自動程式表明身分、留聯絡方式。
    #: SearXNG 的 `config/searxng/settings.yml`（`general.contact_url`）另有一份，換的話兩邊一起換
    webpage_contact_url: str = "https://github.com/jjasoncool/"
    #: 同一個行程對這幾個站各自最多同時開幾個連線（Wikimedia 要自動程式別同時連太多；bot 與 search-mcp 各算各的）
    wiki_max_connections: int = 2

    # ---------- 向量（語意）搜尋：P3 ----------
    # 開關在 settings/switches.json 的 search_vector_mode（改了就生效）；這裡只放細項參數
    #: pgvector 的邏輯表名（實體表名由 HYBRID_RETRIEVAL_SETTINGS.physical_table 加前綴並消毒）
    vector_table: str = "search_chunks"
    #: 只把這天之後的文章算向量。先做最近的（最常被問到），舊資料之後再補
    vector_since: str = "2026-01-01"
    #: 巴哈只算這幾類討論串（標題開頭的【】）；閒聊串量大、答案少
    vector_bahamut_categories: tuple[str, ...] = ("攻略", "心得", "情報", "問題")
    #: 切段：每段最多幾個字、相鄰兩段重疊幾個字（答案剛好跨在切點上時，至少有一段是完整的）
    chunk_max_chars: int = 500
    chunk_overlap_chars: int = 80
    #: 一次送幾段去算向量
    embed_batch_size: int = 16
    #: 向量那一路撈幾段（同一篇多段只算一次，所以實際文件數會更少）
    vector_candidates: int = 60
    #: 向量那一路的門檻：餘弦距離（1－相似度）超過就不算，None＝不設。0.35 是 2026-10-08 依距離分布與考卷
    #: A／B 兩半選出來的（沒門檻時，不相關的新文章會把關鍵字找對的結果擠下去）
    vector_max_distance: Optional[float] = 0.35
    #: 名次融合（RRF）的 k 與兩路權重
    rrf_k: int = 60
    lexical_weight: float = 1.0
    vector_weight: float = 1.0
    #: 查詢要加的任務說明：這類 embedding 模型要求「查詢」前面寫明任務（文件本身不加），
    #: 少了這段，問句和答案段落的相似度會明顯變差。依模型建議用英文寫
    query_instruction: str = (
        "Given a question from a game community member, retrieve forum posts or official announcements "
        "that answer it"
    )

    #: 搜尋時算問句向量、重新排序要排 GPU 的隊。這是**一次搜尋共用**的等待額度（秒）：向量那步等不到，重排就不再等；
    #: 向量那步花掉的時間也從額度扣（bot 正在產生長回答時，不讓搜尋跟著乾等一兩分鐘；2026-10-08 實測兩步各等 10 秒白等 20 秒）
    query_gpu_wait_seconds: float = 10.0
    #: 一次搜尋超過這麼多秒，就把每一步（同步、向量、關鍵字、重排）花的時間寫進 log，找出慢在哪裡
    slow_search_log_seconds: float = 3.0

    # ---------- 重新排序（reranker）：P4 ----------
    # 開關在 settings/switches.json 的 search_rerank_mode；模型名稱在 llm_runtime_config.json 的 rerank_model
    #: 重排前幾篇（關鍵字＋向量合併後的名次）；越多越慢，每篇要讀一次
    rerank_candidates: int = 30
    #: 每篇送給 reranker 的長度（字）：標題＋文件裡和問題最相關的那一段
    rerank_passage_chars: int = 500
    #: 巴哈同一個討論串在前段最多留幾樓（重排之後算），其餘移到最後。每一樓都帶著討論串標題，標題對得上時一串的樓層會把
    #: 前段佔滿；只留一樓時，reranker 把回覆排在主文前面的題目會丟掉主文（考卷 q28）；0＝不收斂
    thread_floors_kept: int = 2

    # ---------- 新舊 ----------
    #: 「近期」名單看最近幾天：同一組關鍵字只在這段時間裡再排一次。問「這次的前瞻兌換碼」時，歷年的兌換碼文章
    #: 都一樣像，撈候選的上限會讓最新那篇進不了重排；0＝不做
    recent_days: int = 30
    #: 近期名單的前幾篇保證進重排：接在前 `rerank_candidates` 篇後面一起重排（重排最多多讀這幾篇；不加分；
    #: 不占原本候選的位置，排在範圍最後幾格的舊題目答案才讀得到；0＝不保留）
    recent_slots: int = 5
    #: 問句帶 `latest_cue_words` 時，重排分數每舊一年扣多少。reranker 對答得到的文章幾乎都給 0.99 以上、
    #: 分不出哪篇是最新的；扣這一點只讓差不多同分的新文在前，差 0.01 以上的照分數排；0＝不扣
    rerank_recency_per_year: float = 0.01
    #: 問的是最新的那一次：問句或查詢字裡有這些字才扣舊。沒這麼問時不扣（問過去某件事時正確答案就是舊文）
    latest_cue_words: tuple[str, ...] = (
        "這次", "這一次", "本次", "這期", "最新", "現在", "目前", "最近", "今天", "這週", "本週",
        "這版", "這個版本", "下一版", "下個版本", "下版本",
    )

    # ---------- 常駐服務（docker-compose 的 search-mcp）----------
    #: MCP 走 HTTP 時聽的位址與 port。容器裡要聽 0.0.0.0，主機那端由 compose 只綁 127.0.0.1
    mcp_host: str = "0.0.0.0"
    mcp_port: int = 8765
    #: 允許的 Host 標頭（MCP 套件防 DNS rebinding）：本機連進來、或同一個 docker 網路用服務名稱連
    mcp_allowed_hosts: tuple[str, ...] = ("127.0.0.1:*", "localhost:*", "search-mcp:*")
    #: 來源位址在這幾段子網裡的請求不收（`llm.mcp_server.source_guard`），`mcp_allowed_gateways` 列的位址除外：
    #: 瀏覽器備援的那張 docker 網路（docker-compose 的 `browser-net`，子網與閘道寫死在那裡，兩邊要一樣）。瀏覽器開的是
    #: 外面的網頁，網頁裡的程式不能叫得動 search-mcp 的工具；瀏覽器備援也只在瀏覽器的位址會被擋時才用
    mcp_blocked_subnets: tuple[str, ...] = ("172.20.0.0/16",)
    #: 被擋的子網裡放行的位址：那張網路的閘道。主機經發佈的 port（127.0.0.1:8765）連進來時，容器看到的來源是它所走
    #: 那張網路的閘道位址；那張網路上的容器連進來的來源是容器自己的位址，不會是閘道，發佈的 port 又只綁主機的
    #: 127.0.0.1，容器沒辦法繞到閘道那邊再進來。放行它，主機不管從哪張網路進來都通。每個位址都要落在被擋的子網裡
    #: （對不上時那個位址等於沒放行、瀏覽器備援不用並在狀態面板講原因；這兩個設定讀不懂時 search-mcp 不啟動）
    mcp_allowed_gateways: tuple[str, ...] = ("172.20.0.1",)
    #: 收到停止訊號後，還開著的連線最多等幾秒就關掉。Claude Code 的 MCP 客戶端會一直連著，
    #: 不設上限的話 uvicorn 會等到 Docker 的 10 秒 SIGKILL，收尾都沒跑
    mcp_shutdown_grace_seconds: float = 2.0
    #: 背景每幾秒同步一次（`services.search.background`）。比搜尋時的同步間隔（`sync_min_interval_seconds`）短，
    #: 搜尋時就幾乎輪不到自己同步；巴哈爬蟲每小時重存約 2 萬列，趁剛寫完還在記憶體快取時先消化
    background_sync_seconds: float = 50.0
    #: 每日維護（同步索引、補算新文章的向量）的時刻；過了 `nightly_deadline` 還沒做就等明天，
    #: 不在 04:00～07:30 維護時段（人格萃取、persona agent 用模型）裡搶 GPU
    nightly_at: time = time(3, 0)
    nightly_deadline: time = time(4, 0)

    model_config = SettingsConfigDict(env_prefix="SEARCH_", extra="ignore", frozen=True)


SEARCH_SETTINGS = SearchSettings()


class BrowserSearchSettings(BaseSettings):
    """網搜的瀏覽器備援（`llm.retrievers.web.browser_search`）：SearXNG 查不到或壞了時，請無頭瀏覽器開搜尋引擎的結果頁。
    開關在 settings/switches.json 的 `web_browser_fallback_mode`。次數與間隔都往少的方向設：這些引擎對連續的自動查詢
    很敏感，被要求驗證之後要等很久才恢復。"""

    #: 瀏覽器服務（Camofox 的 REST API）的網址：docker-compose 的 `camofox`，只在 `browser-net` 上
    camofox_url: str = "http://camofox:9377"
    #: 開分頁時報給瀏覽器服務的使用者名稱（它照這個分開 cookie 與分頁）
    camofox_user: str = "web-search"
    #: DuckDuckGo 的地區參數（`kl`）：台灣、繁體中文
    ddg_region: str = "tw-tzh"

    #: 一次查詢整層最多用幾秒（排隊、等間隔、開幾個引擎的頁面都算）；時間到就當這層沒有結果。
    #: bot 那邊等 search-mcp 的時限要加上這段（`llm.retrievers.intel.client`）
    total_seconds: float = 45.0
    #: 開一頁（開分頁、等頁面、跑取出腳本）最多幾秒。實測一頁 5～8 秒
    open_timeout_seconds: float = 20.0
    #: 頁面開了之後最多等幾秒讓結果出現，每隔 `poll_seconds` 看一次、有結果就不等了。實測等 4 秒三個引擎都取得到
    settle_seconds: float = 4.0
    poll_seconds: float = 1.0
    #: 任何兩次開頁之間最少隔幾秒（從上一頁做完算起）：一個引擎沒結果不馬上打下一個，瀏覽器也只給了一顆 CPU
    min_gap_seconds: float = 5.0
    #: 同一個引擎兩次開頁之間最少隔幾秒。實測同一個引擎隔 6 秒連開三次沒被擋，這裡取兩倍
    engine_gap_seconds: float = 12.0
    #: 今天整層最多開幾頁、一般搜尋的每個引擎最多幾頁（開一頁算一次，沒結果也算）。平常一天觸發不到十次；SearXNG
    #: 整天壞掉時每次搜尋都會落到這層，上限是防那種日子把引擎打到要求驗證
    daily_limit: int = 60
    engine_daily_limit: int = 25
    #: 新聞的每個引擎今天最多幾頁。夜間資料庫早上那一輪固定查 8 條新聞（`KnowledgeJobSettings.news_queries`），
    #: SearXNG 壞掉的早上會全落到這層：兩個新聞引擎各 10 頁、合計最多 20 頁，整層還剩 40 頁給白天的一般搜尋
    news_engine_daily_limit: int = 10
    #: 引擎要求驗證或擋下查詢之後停用多久（秒）。SearXNG 那邊被擋的引擎暫避半小時；這裡是整個瀏覽器被認出來，
    #: 再試只會延長封鎖，取久一點
    blocked_cooldown_seconds: float = 21600.0
    #: 頁面開得了卻拆不出任何一筆，連續幾次就當成對方改版、停用多久（秒）。改版要改取出的寫法，重試沒有用
    unparsed_limit: int = 3
    layout_cooldown_seconds: float = 86400.0
    #: 瀏覽器服務連不上之後，幾秒內不再試（每次查詢都去敲一個沒開的服務只是多等）
    opener_retry_seconds: float = 300.0
    #: 同一個查詢字這段時間內直接用上次的結果（含「沒有結果」）：模型常把查不到的字原樣再查一次
    cache_seconds: float = 600.0
    #: 一次最多回幾筆：跟 SearXNG 那路一次給的（`AskAIWebSettings.top_k`）一樣，模型拿到的量不因為換了來源變多
    max_results: int = 5

    model_config = SettingsConfigDict(env_prefix="WEB_BROWSER_", extra="ignore", frozen=True)
