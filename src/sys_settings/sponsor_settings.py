"""乾爹專屬功能怎麼運作的參數：串用哪幾顆模型、一人同時開幾串、串裡帶幾則、過往對話一頁幾筆、思考強度與輸出上限。

架構定位：基礎層（`sys_settings`），不依賴專案內其他模組。上層：`commands.sponsor_commands`、`commands.llm_commands`
  （/askai 高階的選項）、`llm.sponsor.thread_chat`。下層：無。

介面：
- `SPONSOR_MODELS`：乾爹可選的 Claude 模型（API 的模型 id →（顯示名稱, 選項上的補充）），第一個是預設。
- `SponsorSettings`：其餘參數，可用 `SPONSOR_` 開頭的環境變數覆寫。

規則：
- 額度（這期總額、每人上限）在 llm_runtime_config.json 的 `claude.budget`（用量帳讀），開不開在 settings/switches.json；
  這裡只放功能怎麼運作。
- `SPONSOR_MODELS` 的每一顆都要在 llm_runtime_config.json 的 Claude 清單上（不在清單上的名字會被送到本地後端；測試守著）。
- Discord 的選項在載入時就定好，改模型清單要重啟。
"""
from pydantic_settings import BaseSettings, SettingsConfigDict

#: 乾爹可選的 Claude 模型：API 的模型 id →（顯示名稱, 選項上的補充）；第一個是預設
SPONSOR_MODELS: dict[str, tuple[str, str]] = {
    "claude-sonnet-5-5": ("Sonnet 5.5", "乾爹專屬"),
    "claude-opus-5-5": ("Opus 5.5", "乾爹專屬，花費兩倍"),
}


class SponsorSettings(BaseSettings):
    #: 一個人同時開著幾串：開新串或舊串解封後超過，就封存最久沒動的那串（照資料庫的最後活動時間算）
    max_open_threads: int = 2
    #: 閒置多久 Discord 自動封存（分鐘；Discord 只收 60、1440、4320、10080）
    idle_archive_minutes: int = 1440
    #: 串裡帶最近幾則給模型（從 Discord 讀，只留擁有者的話與 bot 的回答）
    history_messages: int = 40
    #: 這一輪還沒回的那幾則裡最多帶幾張圖（近的優先；動圖拆成幾幀仍算一張）
    history_images: int = 3
    #: 其中最多幾張動圖、所有圖加起來最多幾幀（跟插話一樣：幀多了回得慢，交給 Hermes 時每幀都要預扣）
    image_max_animated: int = 1
    image_max_count: int = 9
    #: 抓不到幾張就不再抓：外站的網址圖一張抓不到最久要等兩個網址各自逾時，圖床卡住時整輪會被拖好幾分鐘
    image_max_misses: int = 2
    #: 他剛貼的連結還沒長出預覽時，讀串前最多等幾秒（貼成網址的圖要等預覽長出來才認得）
    link_preview_wait_seconds: float = 3.0
    #: 「我的過往對話」一頁幾串
    page_size: int = 10
    #: 串名＝擁有者第一句的前幾個字
    title_chars: int = 20
    #: 串裡的思考強度（跟 /askai 高階一樣：low 常常不查就下結論）
    effort: str = "medium"
    #: 輸出上限（思考也算在裡面，至少留 16K）
    max_tokens: int = 16000
    #: 「還能聊幾則、問幾題」用的平均花費（美元）：聊天每則約 0.08（照串裡實際記的帳，查過情報的一則就在這附近），
    #: 10 美元約 125 則；/askai 高階 10 美元約 90～100 題
    chat_usd_estimate: float = 0.08
    askai_usd_estimate: float = 0.1
    #: 交辦研究：單件預算上限（美元）與時間上限（秒）；剩的不到 `research_min_usd` 就不收單（至少要夠一般的花費：
    #: 轉送端點每次請求先照全額估計，預算太小的研究在收尾前就被擋下、沒有報告）
    research_budget_usd: float = 2.0
    research_max_seconds: int = 900
    research_min_usd: float = 0.6
    #: 報價上寫的一般花費（Hermes 查十幾輪）
    research_estimate: str = "0.3～0.6"
    #: 報價的確認按鈕幾分鐘內有效
    research_quote_minutes: int = 30

    model_config = SettingsConfigDict(env_prefix="SPONSOR_", extra="ignore", frozen=True)
