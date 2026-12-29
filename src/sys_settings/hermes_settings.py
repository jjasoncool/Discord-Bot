"""Hermes（bot 的附屬 agent）相關設定：bot 對它開的本地模型端點與線上模型轉送端點，以及 bot 叫它開工作用的網址、
provider 名稱、輪詢與收尾的時間。

架構定位：基礎層（`sys_settings`），只依賴 `sys_settings.paths`（log 資料夾）。上層：`services.llm_proxy`、`services.notify_server`、`services.hermes_jobs`、
`services.hermes_tools`、`services.claude_documents`（做檔跟轉送端點打同一個上游）。下層：無。

介面：`HermesSettings`。

規則：
- 金鑰由環境變數 `HERMES_API_KEY` 給；compose 從 `.env` 帶進 bot，也以 `API_SERVER_KEY` 帶進 hermes 容器，兩個方向同一把。
  對話的 profile 另一把 `HERMES_CHAT_API_KEY`（寫在那個 profile 自己的設定裡）。
- 沒設金鑰就不開模型端點。和通知密鑰「沒設就放行」不同：模型端點會占用顯示卡，不能沒驗證就開。
- Hermes 設定裡的本地模型名稱寫 `proxy_model_alias`（固定代稱），不寫主模型的真名：真名只在 bot 的 LLM runtime 設定檔。
- 線上模型轉送端點（Claude 與 OpenAI 共用）另用一把 `HERMES_RELAY_KEY`，沒設就不開。不和 `HERMES_API_KEY` 共用：那把已經同時
  用在 bot 叫 Hermes 與 Hermes 打本地模型兩個方向。格式用 hex（`openssl rand -hex 32`）：`sk-ant-` 開頭的權杖 Hermes 會
  當成 OAuth、改寫請求。

- bot 給 Hermes 叫的工具端點（聊天搜尋、讀圖、做檔）另用一把 `HERMES_TOOLS_KEY`，沒設就不開；Hermes 對話 profile 的設定在
  那幾個 MCP 條目的 headers 帶同一個值。不和上面幾把共用：各自擋的是不同方向的請求。

- `soul_path` 只能是指到 SOUL.md 的絕對路徑（載入時檢查）：Hermes 的設定目錄整個掛進 bot，寫錯檔會蓋掉它的設定。

例外與決策：等鎖上限、本文大小、輸出長度上限是參數不是開關，所以放這裡而不是 `settings/switches.json`。
"""
from pathlib import PurePosixPath

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from sys_settings.paths import LOGS_DIR


class HermesSettings(BaseSettings):
    #: bot 與 Hermes 雙向共用的金鑰；空字串＝不開 /v1 端點
    api_key: str = ""
    #: 一次轉發最多等 GPU 閘門幾秒；超過回 503 讓 Hermes 自己退避重試，不讓它的請求在 bot 裡排成一長串
    proxy_max_wait_seconds: float = 120.0
    #: 回 503 時給的 Retry-After（秒）
    proxy_retry_after_seconds: int = 30
    #: 請求本文上限（aiohttp 預設 1 MiB，長 context 的對話會超過）
    proxy_max_body_bytes: int = 32 * 1024 * 1024
    #: 每次呼叫最多讓模型寫幾個 token：串流時每一塊都會續租，租約擋不住寫不停的模型，只能靠這個上限
    proxy_max_tokens: int = 4096
    #: 模型端點認的固定代稱：Hermes 的設定寫這個名字，bot 轉送時換成當下的主模型，換主模型時 Hermes 設定裡的模型名稱
    #: 不用跟著改（它帶的其他參數照原樣送）。空字串＝不認代稱，只收主模型的真名
    proxy_model_alias: str = "bot-mainmodel"
    #: 租約比 LLM 逾時再多幾秒：第一塊要等 prompt 讀完才來，64k 冷讀約 200 秒，所以 LLM_TIMEOUT 本身要比冷讀長
    #: （.env.template 用 300）；載入完成會續一次租，之後每一塊續一次
    proxy_lease_extra_seconds: float = 30.0
    #: 線上模型轉送端點的金鑰（只在 Hermes 與 bot 之間使用）；空字串＝不開轉送端點
    relay_key: str = ""
    #: 轉送給哪裡（Anthropic 官方 API；做檔也打這裡）
    relay_upstream: str = "https://api.anthropic.com"
    openai_upstream: str = "https://api.openai.com"
    #: 等上游下一塊資料最多幾秒：Opus 長時間思考時中間沒有輸出，不設總時長上限，只看多久沒動靜
    relay_read_timeout_seconds: float = 300.0
    #: Hermes 帶工作編號的標頭（config.yaml 的 `session_affinity_header` 要設成同一個名字）
    relay_job_header: str = "X-Bot-Job"
    #: 群主自己的工作送給 Claude 的請求寫在這裡（只留最新一份）：實測時看 Claude 實際收到的提示
    relay_prompt_log_path: str = str(LOGS_DIR / "claude_prompt.txt")
    #: Hermes 的 API server（bot 開長工作的地方；compose 裡的服務名與 port）
    api_url: str = "http://hermes:8642"
    #: 等長工作做完時多久問一次狀態（秒）
    job_poll_seconds: float = 5.0
    #: 叫停之後最多再等幾秒讓它真的停下
    job_stop_grace_seconds: float = 60.0
    #: 做完後最多等幾秒讓轉送端點把最後幾筆結算寫完
    job_settle_wait_seconds: float = 10.0
    #: 問狀態連續失敗幾次就放棄這件（Hermes 掛了；Hermes 重開後回 unknown 也是放棄）
    job_max_poll_errors: int = 12
    #: 開長工作時指定的 Hermes provider（config.yaml 的 providers 條目名稱），照工作區分：兩個工作區的轉送網址不同，
    #: 只送模型名稱 Hermes 會用全域預設的 provider
    job_provider_sponsor: str = "claude-sponsor"
    job_provider_nightly: str = "claude-nightly"
    job_provider_openai_sponsor: str = "openai-sponsor"
    job_provider_openai_nightly: str = "openai-nightly"
    #: 長工作（交辦研究、夜間）每次呼叫線上模型的輸出上限（token）。Hermes 一律要 128K，轉送端點夾到這件工作的上限，
    #: 預扣時把上限的輸出費用也算進去；工作自己有給就用工作的（對話用乾爹的 `max_tokens`）。不設更大：每次呼叫都先扣
    #: 「上限 × 這顆模型的輸出單價」，上限越大，研究越早被請去收尾
    job_max_output_tokens: int = 16000
    #: 對話用的 Hermes profile（自己一份設定、記憶與工具；API 路徑前面加 `/p/<名稱>`）
    chat_profile: str = "chat"
    #: 對話 profile 的 API server 金鑰（`HERMES_CHAT_API_KEY`）：具名的 profile 不沿用預設那份的金鑰；空字串＝叫不到
    chat_api_key: str = ""
    #: 交給 Hermes 的對話（乾爹串、/askai 高階）每則最多花多少（美元）。轉送端點每次呼叫照這件剩下的預算夾輸出上限、
    #: 到頂回 402，發問者看到「線上模型暫時用不了」、改由本地接手
    chat_budget_usd: float = 1.0
    #: 每則最多跑幾秒，到了叫停（Hermes 停下、刪掉 session 才算結束）
    chat_max_seconds: float = 180.0
    #: 多久問一次做完了沒（秒）：對話要回得快
    chat_poll_seconds: float = 1.0
    #: 同時交給 Hermes 的對話最多幾件，多的在 bot 排隊（Hermes 的 max_concurrent_runs 是 6：對話 4、交辦研究與夜間各 1；
    #: Hermes 滿了直接回 429、不排隊）
    chat_slots: int = 4
    #: Hermes 設定裡 bot 自己的工具端點（MCP server 條目名稱）：聊天搜尋、讀圖、做檔。Hermes 叫它們時工具名是
    #: `mcp__<條目>__<工具>`，轉送端點從 Claude 的回應先記下「哪件工作要叫什麼」，工具端點收到呼叫時照這個認是哪件
    tools_mcp_servers: tuple[str, ...] = ("bot_chat", "bot_images", "bot_docs")
    #: 記下的工具呼叫最多留多久（秒）。平常在結果帶回下一個請求時就丟掉，這個只是保險（例：那件工作中途被叫停）；
    #: 不設短：Hermes 一輪的 MCP 呼叫依序跑、同一個 server 共用一把鎖，排在後面的要等好幾分鐘才真的送出
    tools_ticket_seconds: float = 1800.0
    #: Hermes 設定裡 search-mcp 的條目名稱：它的網路搜尋 SearXNG 壞掉時會打 bot 的網搜轉送，轉送端點照 Claude 回應裡
    #: 記下的 `mcp__<這個>__internet_search` 認是哪件工作叫的、記在那件的帳上
    search_mcp_server: str = "intel"
    #: Hermes 預設 profile（交辦研究、夜間）可以帶的內建工具：技能三個、待辦一個（api_server 的工具組只給 skills、todo）。
    #: 其他內建工具（記憶、搜 session、終端機…）出現在請求裡＝設定被改壞了，轉送端點整件拒絕：它們會把一位乾爹的資料帶給別人
    default_builtin_tools: tuple[str, ...] = ("skills_list", "skill_view", "skill_manage", "todo_list")

    #: bot 給 Hermes 叫的工具端點（MCP：聊天搜尋、讀圖、做檔，`services.hermes_tools`）的金鑰（`HERMES_TOOLS_KEY`）：Hermes
    #: 對話 profile 的設定在這幾個條目的 headers 帶 `Authorization: Bearer <同一個值>`。空字串＝不開端點
    tools_key: str = ""
    #: 工具端點聽的位址與 port：容器裡聽所有介面；compose 沒對主機開，只有同一個 docker 網路連得到
    tools_host: str = "0.0.0.0"
    tools_port: int = 5100
    #: 允許的 Host 標頭（MCP 套件防 DNS rebinding）：Hermes 用服務名稱連，本機測試用 127.0.0.1
    tools_allowed_hosts: tuple[str, ...] = ("discord-bot:*", "127.0.0.1:*", "localhost:*")
    #: 請求本文上限：做檔的參數是整份內容（中文經 JSON 轉義每字 6 bytes，內容上限 6 萬字約 360 KB）
    tools_max_body_bytes: int = 1024 * 1024
    #: Hermes 設定裡各個 bot 工具的逾時（秒；config.yaml 的 mcp_servers 那幾個條目的 timeout 要設成一樣）。Hermes
    #: 排隊等同一個條目的鎖也算在裡面；到了就當這次失敗、記成那個條目的一次錯。做檔只收單（檔在背景做），等不久
    tools_hermes_timeouts: dict[str, float] = {"chat_search": 90.0, "read_images": 300.0, "make_document": 60.0}
    #: bot 這邊每次最多跑幾秒：比 Hermes 的逾時短，跑不完回一句請模型就手上的資料回答，Hermes 不會記成錯。另外也不跑過
    #: 那件工作被叫停的時刻（`RelayJob.ends_at`，對話是 `chat_max_seconds`）
    tools_call_caps: dict[str, float] = {"chat_search": 60.0, "read_images": 240.0, "make_document": 30.0}
    #: 算還剩多少時間時多留的秒數（結果送回 Hermes 的路上）
    tools_reply_margin_seconds: float = 10.0

    #: Hermes 預設 profile 的身分檔（compose 把 Hermes 的設定目錄掛在 bot 的 /hermes）。bot 在那個目錄只寫這一個檔：
    #: 那裡也有 Hermes 的設定、金鑰與記憶。空字串＝不寫
    soul_path: str = "/hermes/SOUL.md"

    model_config = SettingsConfigDict(env_prefix="HERMES_", extra="ignore", frozen=True)

    @field_validator("soul_path")
    @classmethod
    def _only_soul(cls, value: str) -> str:
        # 設錯路徑時寧可起不來：寫到別的檔會蓋掉 Hermes 的設定；相對路徑會寫進程式目錄（跟著版控出去）
        if value and (PurePosixPath(value).name != "SOUL.md" or not PurePosixPath(value).is_absolute()):
            raise ValueError("HERMES_SOUL_PATH 只能是絕對路徑、指到 SOUL.md")
        return value
