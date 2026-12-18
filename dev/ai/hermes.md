# Hermes 串接

<!-- 給 AI：這份是歸檔檔，改之前先看完這段
結構：上半部（一頁看懂、時間線、定案與理由、踩過的坑）是整理過的重點；「## 原文」以下是當時的紀錄。
新增一段：
1. 原文放在「## 原文」目錄表下方的最前面，照現有各段的格式（## 標題、> 摘要與關鍵字、<details> 包正文，標籤前後各空一行）。
2. 目錄表加一列；dev/README.md 的「依日期」加一列。
3. 同一輪更新上半部，並把下面的「整理到」改成新段的日期。
不要改：原文正文、既有的段落標題（README 和其他檔用標題當錨點）。
找細節用搜尋，不必整份讀。改完跑 python3 dev/check.py。完整規則：AI_HANDOFF_AND_TODO.md「本檔維護規則」的「歸檔放哪」。
整理到：2026-12-06
-->

> 現況、待決與待做以交接檔為準：[Hermes 串接](../../AI_HANDOFF_AND_TODO.md#hermes-串接)。
> 這裡是歷史。上半部是整理過的重點；「原文」是當時的紀錄，提到的檔名、函式、狀態可能已經改了。

## 一頁看懂

這個主題管 Hermes（`nousresearch/hermes-agent` 映像，跑在 `hermes` 容器）怎麼接進 bot：交辦研究、夜間資料庫、乾爹串與 /askai 高階的 Claude 題目交給 Hermes 跑，Hermes 打 Claude 時經 bot 的轉送端點記帳、叫 bot 的工具。設定、金鑰、網路與維護須知在交接檔。

- **11-17**：群主要 bot 的提示詞學 Hermes 的「分層、依模型名稱加一段補丁」（只學做法，不搬檔名與目錄），後來做成 `persona_system` 與 `settings/prompts/models/` 的模型補丁。當時 Hermes 本身的串接還暫停。
- **11-26 舊題**：恢復串接、大腦改 Claude。HM-Q4 不釘版、照舊 `stable`；HM-Q6 拿掉 compose 的 `profiles`、跟 bot 一起啟動（11-30 套用）；舊的服務順序（日報 → 週報 → /配隊 → 補課）作廢；一題打 9 次、搶 GPU 的問題改用 Claude 後變成花費，由每件預算管。
- **11-30～12-02**：設定、金鑰、網路與資源做完並驗過；12-02 查到健康檢查（discord-bot 是 healthy）與預設 profile 的工具組 `[skills, todo]` 都已套用。
- **12-02～12-06 HM-Q7**：Hermes 開機時 bot 的工具端點還沒開，12-02 實測缺約 8 分鐘。先做「轉送端點記缺口、連著缺超過 10 分鐘面板標黃」，12-06 群主選維持、結案。
- **12-03～12-04 升版不怕壞**：群主要「備份、pull、`up -d` 就能跑」。做了標頭值認不到時照題目內容認工作（HU-Q1）、擋 Hermes 展開題目裡的 `@file:` 這類引用（HU-Q6）、升級指令 `scripts/hermes_upgrade.py`（HU-Q3）。付費的自檢做完了但不進 repo（HU-Q7）。
- **12-04 主機腳本**：升級指令與每日備份放根目錄 `scripts/`、測試在主機跑（HU-Q10～Q13），lint 與型別檢查也涵蓋 `scripts`（HU-Q14）。
- **12-04 18:41 升到 0.23.6**：群主自己跑升級指令，Hermes 把設定檔格式從 51 升到 56。12-05 查到 chat 的 `api_server: []` 在新版變成「什麼工具都不給」，乾爹串與 /askai 高階一度沒有任何工具；改成明列 MCP 條目，並把 Hermes 設定掛進 bot，讓守衛在容器測試與啟動 gate 跑得到（HF-Q1）。
- **12-03～12-04 讀附檔**：群主要 /askai 與乾爹串讀得懂 PDF、簡報、Word、Excel，本地與線上都要。12-03 深夜定先接線上（線上只有乾爹有，第一期只有乾爹串與 /askai 高階），12-04 定讀檔先只給乾爹、本地穩定後才開放（同一輪 FR-Q1、FR-Q2 甲：殼與線上後端分開、固定 Sonnet 5.5）；Word、簡報、Excel 在 bot 這邊轉成文字再交給讀的後端，PDF 原檔給 Claude，不用 Anthropic 沙箱（LD-Q2）。分支 `fileread` 第 1～14 步做完、還沒進 master；12-06 排成讀檔第二段（見乾爹區塊）。
- **12-04～12-05 順帶談的備份與 Telegram 媒體**：每日備份排進主機 crontab（BK-Q1 乙，子指令 BK-Q2～Q4 定了還沒做）；Telegram 媒體留多久、要不要掛 Windows 的資料夾還沒定案，題目留在交接檔。

**被取代的做法**（12-18 群主定：功能被取代或棄用時，dev/ 裡過時的內容可以清除。下面這些原文照搬，清不清另外問）

- 11-17「Hermes 本身的串接照舊暫停」：11-26 恢復串接取代。
- 「Spike A、B 先用 0.22.5、升 0.23.5 另外一步」與待做「升 0.23.5」：12-04 直接升到 0.23.6。
- 自檢（HU-Q2、HU-Q4、HU-Q5，規格第 7～11 步）：HU-Q7 定不進 repo，程式只留在另存的 bundle。
- 升級寫成 Makefile 的兩行、主機腳本放 `src/scripts/`：主機沒裝 make，HU-Q12 拿掉 Makefile 那兩行；HU-Q10 搬到根目錄 `scripts/`。
- 讀檔：工具 `read_file` 改名 `read_attachment`；「一種格式一個後端」改成「功能 × 格式 → `{convert, read}`」；FU-Q1～Q3、Q5 被群主 12-03 深夜定的方向答掉（FU-Q4 本地做檔這批不做、之後再談）；LF-Q1、LF-Q2 被 LD 那組取代；FR-Q3（/askai 加 `file` 參數）被 12-06 的「`image` 改成一個附件選項」取代。
- 備份與媒體：SH-Q1～Q3（VirtualBox 共用資料夾）被 MT-Q1～Q3 取代；ND-Q1～Q4（加大虛擬硬碟、不掛 Windows）是誤解群主的意思，作廢。

**歸檔時（12-18）的狀態**

- [x] 設定、金鑰、網路與資源（11-30）；健康檢查與預設 profile 的工具組（12-02 查已套用）
- [x] 照題目內容認工作、擋 `@` 展開、升級指令、主機腳本搬到 `scripts/`（12-04 進 master）
- [x] 升到 0.23.6（12-04）；chat 拿不到工具修好、守衛進啟動 gate（12-05～06）；之後對話與夜間工作都照常跑完
- [x] HM-Q7 結案（12-06）
- [ ] HU-Q8 升級後的功能測試、HU-Q9 備份怎麼清，還沒答
- [ ] 讀附檔分支還沒進 master（讀檔第二段）
- [ ] 技能定期審查、個人記憶、AGENTS.md 欠的幾列
- [ ] 每日備份的 crontab 子指令還沒做；Telegram 媒體的保留還沒定案

最新狀況看交接檔。

## 時間線

| 日期 | 發生什麼 | 結果 |
|---|---|---|
| 11-17 | 群主重提：提示詞學 Hermes 的分層與模型補丁 | 只學做法、不搬檔名；Hermes 串接照舊暫停 |
| 11-26 | 恢復串接、舊題定案 | HM-Q4 不釘版、HM-Q6 拿掉 `profiles`；服務順序作廢 |
| 11-30 | 設定、金鑰、網路與資源上線並驗過 | 兩個 profile 都從 `/run/secrets` 讀金鑰 |
| 12-02 | 查健康檢查與預設 profile 的工具組；HM-Q7 先做記缺口 | 兩項都已套用；05:32 重啟 bot 緊接著重啟 hermes，缺約 8 分鐘 |
| 12-03 | 升版方向（HU-Q1～Q3）、規格 14 步；讀附檔提出（FU-Q1～Q5） | 第 1～13 步與擋 `@` 在副本做完，完整測試 4,958 個過；群主定讀檔先接線上 |
| 12-04 凌晨 | HU-Q6 甲、HU-Q7 甲；FR-Q1～Q3 甲；LD-Q2 先做本地轉檔 | Hermes 那批縮成分支 `lean`（11 個 commit）；12-04 02:3x 重開機，暫存區清空，從 bundle 還原 |
| 12-04 15:4x | 讀檔分支第 1～14 步做完 | `fileread` HEAD `bc75a42` |
| 12-04 18:41 | 群主跑升級指令 | 0.22.5 → 0.23.6；設定檔格式 51 → 56；內建技能更新 18 個、新增 1 個 |
| 12-04 晚 | HU-Q10～Q14、BK-Q1～Q4 定案 | Hermes 那批一步一個 commit 進 master；每日備份搬到 `scripts/`；crontab 子指令還沒做 |
| 12-04 23:0x～12-05 01:5x | Telegram 媒體與虛擬機外的副本 | 媒體約 50 GB、從沒刪過；SH 被 MT 取代、ND 作廢，其餘待決 |
| 12-05 01:4x | 發現 0.23.6 的 chat 拿不到任何工具 | HF-Q1 甲：明列 MCP 條目（12-05 進 master）；Hermes 設定掛進 bot、守衛進 gate（12-06 合進 master） |
| 12-06 | HM-Q7 群主選甲 | 結案 |

## 定案與理由

| 決定 | 為什麼 |
|---|---|
| 標頭值認不到時照題目內容認工作（HU-Q1） | bot 預先算 Hermes 會帶的標頭值（0.22.5 的內部算法），算法一改所有 Claude 工作都被拒；照內容認之後 pull、`up -d` 就能用 |
| 學到的標頭值不能單獨當憑據，要再加上題目相符或帶著這件自己的工具呼叫 id | Hermes 不保證每個 session 一個值；一個值被兩件工作用過就作廢 |
| 擋 `@` 展開：`@` 後面補一個半形空白，放在登記工作之前（HU-Q6） | Hermes 每件題目都會展開、沒有設定能關，讀得到 `config.yaml`、身分檔、`agent.log`，`@url:` 還繞過出網的名字檢查；不用零寬字元（Hermes 列為注入記號）與全形 `＠`（模型照抄進聊天搜尋會查不到）；放在登記之前，題目指紋才對得上 |
| 自檢不進 repo（HU-Q7 甲） | 照內容認工作做完之後，壞掉幾乎都會在第一次真的使用時冒出來而且不掉錢；自檢約 1,160 行程式、2,250 行測試，一次 6～10 美分 |
| 升級備份放 `data/hermes-upgrade/<時間>/`，不放 `data/backups/` | 裡面有 Hermes 的金鑰；`data/backups/` 的約定是不放金鑰、Windows 會來取 |
| 實作在乾淨副本做、全部做完才套進主目錄、重啟一次 | 轉送端點決定記誰的帳，不能讓中途的重啟載到改一半的 |
| 主機跑的腳本放根目錄 `scripts/`、測試在主機跑（HU-Q10 甲） | 它們正是容器在重啟、不齊全時要用的；守衛對它們只有例外、沒有在保護它們 |
| 主機測試照升級指令自己組的指令真的進 bot 問一次（HU-Q11 丙） | 群主問「用 docker exec 進去問不能嗎」；bot 沒在跑就略過 |
| 升級指令先跑自己的測試、`--force` 跳不過；每日備份只加 `test` 子指令、不在備份前自動跑 | 沒人看著時不要因為測試少一天備份，失敗時面板會紅 |
| 每日備份排進主機 crontab（BK-Q1 乙） | 容器全倒也照跑、不用給任何容器 docker 權限；放 bot 容器要給 docker socket，等於主機 root |
| 讀檔不造 skill | skill 是給有程式執行環境的 agent 的說明加腳本，本地模型沒有沙箱、也不該給 |
| 讀檔的殼與線上後端分開（FR-Q1 甲） | 之後換本地只加一個後端模組 |
| 先做本地轉檔、不做 Anthropic 沙箱（LD-Q2） | 沙箱最慢、最貴、資料在 Anthropic 留 30 天、送出前估不了價 |
| PDF 與文字檔不上傳，內容放進請求本文、送出前先打數 token 端點 | 數 token 不收上傳後的檔案編號，bot 又數不了 PDF 頁數，照頁數估會少估（180 頁可能估 0.14、實收約 2 美元） |
| 工具叫 `read_attachment`，開關 `file_read_mode`、條目 `bot_files` 都不帶 Claude | 怕跟 Hermes 內建的檔案工具撞名；之後換本地後端不用改名 |
| compose 把 `config/hermes` 唯讀掛進 bot（HF-Q1 甲） | 原本 include 對授權表的核對在容器裡一直略過，收工測試與 gate 都跑不到 |

## 踩過的坑

- **同一行設定在新版意思變了**：chat 的 `api_server: []` 在 0.22.5 是「不開內建工具、MCP 照接」，0.23.6 變成什麼都不給。升完只看了 MCP 條目連上幾個工具，沒看實際啟用的工具組，漏掉了。
- **守衛在容器裡一直略過**：`HermesChatConfigTests` 要 `HERMES_CHAT_CONFIG` 或在 repo 根目錄跑，容器沒掛 `config/`，所以收工測試與啟動 gate 都跑不到。
- **bot log 的「工具=[…]」是叫了哪些、不是給了哪些**：驗對話工作有沒有拿到工具，要看轉送端點有沒有記「對話工作的請求少了授權給這件的工具」。
- **升級會改寫 `data/hermes/config.yaml`**：0.23.6 把格式從 51 升到 56，退回舊版要連資料一起換回備份。
- **chat 設定是唯讀掛載**：`_config_version` 寫得比新版小，Hermes 會想遷移、改寫唯讀檔。
- **Hermes 會展開題目裡的 `@file:`、`@folder:`、`@url:`**：沒有設定能關，群友打一行就讀得到 Hermes 資料夾裡的設定與 log。
- **Hermes 開機比 bot 的工具端點早**：初次連線試 3 次就停放、之後每 300 秒才再試；12-02 實測缺約 8 分鐘。
- **主機沒裝 `make`**：Makefile 那兩行在主機用不了，升級指令改用 python 腳本。
- **暫存區是 tmpfs、重開機就清空**：12-04 02:3x 重開機後讀檔副本要從 bundle 還原。長時間的子 agent 工作不要只放在暫存區；一整串的 workflow 遇到每一位都被擋時不會自己停，改成一位一位派。
- **做檔的 `render_guard` 把 `.pdf` 當成圖**：讀檔不能照抄做檔的檢查。

## 原文

新的在前。每段標題下面是摘要，正文在「展開原文」裡。

| 日期 | 段落 | 摘要 |
|---|---|---|
| 2026-12-06 | [Hermes 升版與讀附檔分支（11-17～12-06）](#hermes-串接設定上線後的收尾升版到-0236讀附檔分支與備份排程的討論歸檔-2026-12-18原至-2026-12-06) | 11-30 設定上線後做完的事：健康檢查與工具組、照題目內容認工作、擋 `@` 展開、升級指令、升到 0.23.6 與 chat 拿不到工具的修正、HM-Q7 結案；讀附檔分支與備份、Telegram 媒體討論的經過。 |

## Hermes 串接：設定上線後的收尾、升版到 0.23.6、讀附檔分支與備份排程的討論（歸檔 2026-12-18，原至 2026-12-06）

> 11-30 設定上線後做完的事：健康檢查與工具組、照題目內容認工作、擋 `@` 展開、升級指令、升到 0.23.6 與 chat 拿不到工具的修正、HM-Q7 結案；讀附檔分支與備份、Telegram 媒體討論的經過。
>
> 關鍵字：Hermes、hermes_jobs、llm_proxy、affinity_keys、gwk_、hermes_upgrade.py、backup_daily.py、platform_toolsets、_config_version、@ 展開、HM-Q4、HM-Q6、HM-Q7、HU-Q1～Q14、HF-Q1、FU-Q1～Q5、FR-Q1～Q3、LF-Q1～Q3、LD-Q1～Q3、BK-Q1、SH-Q1～Q3、ND-Q1～Q4、fileread、read_attachment、file_reading、office_converter

<details>
<summary>展開原文（約 30,961 字）</summary>

> 從 `AI_HANDOFF_AND_TODO.md`「Hermes 串接」區塊（`hermes-integration`）搬出的已完成事項；交接檔只留現況、規則與坑、未定案、待做。交接檔裡改寫過的行（版本、健康檢查、題目的結論這類）這裡留改寫前的原文；夾在中間、還留在交接檔的行（讀檔分支的現況、HU-Q8、HU-Q9、備份與 Telegram 媒體還沒定案的題）不在這裡。

### 原開頭說明

11-26 定案恢復串接：大腦改 Claude、經 bot 轉送，只做交辦研究與夜間資料庫。定案與待做在「線上模型與乾爹專屬功能」區塊，這裡只留 Hermes 本身的現況、設定、維護須知與舊題結論。

11-17 使用者重提：bot 的提示詞採用 Hermes「分層、依模型名稱加一段補丁」的做法（看過容器裡的 `agent/system_prompt.py`、`prompt_builder.py`：身分一個檔、說明分塊、`_model_gate` 照模型名稱含的字加說明、分 stable／context／volatile 三層），不搬它的檔名與目錄；細節記在插話區塊。Hermes 本身的串接照舊暫停。

### 原「現況（11-30）」

- Hermes 0.22.5（compose 用 `stable` 標籤）。一個 gateway 行程服務兩個 profile：預設（交辦研究、夜間）與 `chat`（乾爹串、/askai 高階，API 在 `/p/chat`）；跟其他服務一起啟動（11-30 拿掉 `profiles`）、`cpus: "1.0"`、`mem_limit: 1g`（平常約 270 MB）。
- 設定分三處：`config/hermes/managed.yaml`（進版控；唯讀掛到 `/etc/hermes/config.yaml`，Hermes 把它疊在每個 profile 上、同一個鍵它優先：兩個 Claude provider、同時件數 6、壓縮點、session 清理、共用記憶／curator／標題／kanban 關）；`config/hermes/chat/config.yaml` 與 `SOUL.md`（進版控；唯讀掛到 `profiles/chat/`：模型、只給 MCP 三條、輪數 7、關記憶／標題／背景複查／curator／kanban、平台提示、金鑰讀法）；`data/hermes/config.yaml`（不進版控、高風險資料；預設 profile 專屬：本地模型那段、`platform_toolsets.api_server`、intel 那條 MCP）。

### 原「定案（11-30）」

- 版本：Spike A、B 先用 0.22.5（程式照它核對：`gwk_` 標頭算法、chat 設定鍵、session 清理 API）；升 0.23.5 另外一步。compose 是 `stable` 標籤，升級前不要 `docker compose pull`。
- 健康檢查（11-30 使用者同意）：bot 的 healthcheck＝5000 的 `/health` 回 200，有設 `HERMES_TOOLS_KEY` 時 5100 也要接得通（回 401 也算）；起動期 5 分鐘內每 10 秒查、之後每 5 分鐘（每次在 `discord_bot.log` 多一行 GET /health）；hermes 的 `depends_on` 等 bot `service_healthy`、search-mcp `service_started`。compose 已寫、還沒套用。
- 記憶與技能（11-30 定案，取代 11-26 的「關記憶、技能」）：預設 profile（研究、夜間）共用記憶關、技能開，使用者定期審查 Hermes 寫的技能；chat 不變（記憶、技能都關）。managed 寫共用記憶、curator（不讓它在背景改寫技能，審查看到的才是工作當下寫的）、標題、kanban 關；chat 的設定照樣寫一份（退回乙或 managed 改動時 chat 自己仍完整）。預設 profile 的 `platform_toolsets.api_server` 改成 `[skills, todo]`（見待做）。

### 原「舊題結論（11-26）」

- HM-Q6：拿掉 `profiles`，跟 bot 一起啟動。（11-30 已套用）
- 升級：0.23.4（11-24）起修掉 2 核機器上同時只能跑幾件的問題；11-30 定成 Spike A、B 先用 0.22.5、升 0.23.5 另外一步（見「定案（11-30）」與「維護須知」的升版核對）；升前先停容器、整個 `data/hermes` 備份，升級後 state.db 退不回舊版。
- 一題打 9 次、115 秒、搶 GPU 的讓位問題：改用 Claude 後不佔 GPU，變成花費，由每件預算管。
- 服務順序（日報 → 週報 → /配隊 → 補課）：作廢。

### 原「待做」

- [x] Hermes 設定、金鑰、網路與資源（11-30 做完並驗過，見現況）。
- [x] 套用健康檢查（12-02 查：discord-bot 是 healthy，已套用）：`docker compose up -d --force-recreate discord-bot hermes`，一行就會等（compose 先重建 bot、等它 healthy 才起 hermes；加 `--no-deps` 就不等）。避開 04:00～07:30，bot 會停一兩分鐘。這一步也讓 managed 11-30 後加的共用記憶等幾項生效（主機上的檔換過，hermes 重啟後才讀到）。驗：`docker inspect discord-bot --format '{{.State.Health.Status}}'` 是 healthy、chat 的 log 裡 bot_chat、bot_images 第一次就連上。
- [x] 預設 profile 的工具組（12-02 查：`data/hermes/config.yaml` 已是 `api_server: [skills, todo]`）：`cd data/hermes && cp -p config.yaml config.yaml.bak-20261130`，再把 `api_server: [memory, skills, todo]` 那一行改成 `api_server: [skills, todo]`，行尾註解改成「研究與夜間工作用：技能與待辦；查情報走 MCP，不給終端機、檔案、瀏覽器與共用記憶」，`diff config.yaml.bak-20261130 config.yaml` 只差這一行。照原始碼推算下一件工作就生效，保險起見重啟 hermes。
- [ ] 升 0.23.5（另外一步，照「維護須知」的升版核對）。

### 原「未定案」

- ~~HM-Q7 Hermes 連 bot 工具的缺口要不要再補？（現況見「規則與坑（11-30）」：健康檢查只管 compose 起的那次，週日重開機、bot 單獨重啟還會缺最多約 5 分鐘）選項：甲、bot 開好 5100 後通知 Hermes 重連（要先查 Hermes 有沒有給外面叫的重連入口）；乙、轉送端點發現對話工作少了 bot 工具時記一行、私訊群主（看得到缺口，不補）；丙、維持。建議 Spike B 實測 bot 單獨重啟的缺口後再決定。**12-02 照建議：已做「轉送端點記缺口、面板看得到」（`CHAT_TOOL_GAPS`：授權了、請求卻沒帶的工具記從什麼時候開始少，新少的記一行 WARNING、帶回來解除；連著少超過 10 分鐘狀態面板「Claude API」標黃；不帶工具的請求只在對話裡還沒叫過工具時算）。重啟 bot 後看 log 量實際缺多久，再決定要不要做甲。12-02 05:32 使用者先重啟 bot、緊接著重啟 hermes：hermes 05:33:03 起來時 bot 還在跑啟動檢查（gate 59 秒，5100 埠 05:34:08 才開），bot_chat、bot_images 連 3 次失敗後停著，05:41:28 才自己接回，缺約 8 分鐘。重啟 hermes 要等 bot 的 log 出現「已啟動 Hermes 的 bot 工具端點」再下；甲（bot 開好埠後叫 Hermes 重連）值得做，下一輪問。**~~ **12-06 結案（群主選甲：維持「記缺口、連著缺超過 10 分鐘面板標黃」；chat 設定的 bot_* 條目不加 lazy、不改探測間隔）。**
- Hermes 升版要能「備份、pull、up -d 就能跑」（12-03 群主要的方向：保留直接更新的餘裕，不釘版、不做 Dockerfile；映像沒被改過，`docker diff` 只有掛載的設定與帳號檔）。現況最脆的是記帳標頭：bot 預先算 Hermes 會帶的值（0.22.5 的內部算法），算法一改所有 Claude 工作被拒。其餘（思考區塊規則、金鑰讀法、設定鍵、session 清理 API）屬設定與 API，變了現有守門會私訊群主；chat 的工具有 `platform_toolsets.api_server: []` 與關閉清單兩層。
  - 已定案（群主 12-03「開工」，三題都照建議）：HU-Q1 標頭認不到時用請求內容認工作、記住新值、通知群主一次；HU-Q2 升版自檢（版本變了跑一件最小的工作逐項報，面板一顆手動鍵，「全部重測」不花錢）；HU-Q3 升級做成群主自己跑的一個指令（備份、記舊映像、pull、`up -d hermes`、印退回步驟）。
  - 規格（scratchpad `hermes_upgrade/spec.md`，第 8 節是審查紀錄；事實在同資料夾 `facts_hermes.md`、`facts_bot.md`）。14 步：1 轉送端點先讀本文、先認工作再檢查；2 記每件工作回應裡的工具呼叫 id；3 標頭認不到時照題目內容認；4 開工作時登記題目指紋（到這步 HU-Q1 完成）；5 一件工作的請求看到了什麼交回給結果；6 讀 Hermes 版本、查 session 還在不在；7 自檢工作與判定、紀錄檔、手動跑；8 版本變了自動跑；9 狀態面板「Hermes」一項（重測不花錢）；10 面板的付費「Hermes 自檢」鍵與確認畫面；11 啟動版本監看；12 升級腳本；13 Makefile 目標；14 文件。
  - 規格定的做法（審查後）：
    - 認工作：算得出來的標頭值優先、內容不能推翻它；否則第一則 user 訊息去頭尾空白後要跟登記的題目**完全相等**（只留字數與 sha256、不留原文；有圖的題目另收 Hermes 接在後面的 `[Image attached…]` 尾巴）；同工作區、剛好一件才認。**學到的標頭值不能單獨當憑據**（Hermes 不保證每個 session 一個值）：要再加上題目相符，或請求的對話裡帶著這件自己的回應產生過的工具呼叫 id，或（壓縮對話那種一則、沒帶工具的請求）其他登記中的工作都已認到。一個值被兩件工作用過就作廢、之後只照內容認。認不到照舊拒絕、不扣錢。
    - 標頭認得到的平常日子也順便用內容比一次（每件第一個請求、不影響結果），對不上記一行，面板看得到「備援其實不會動」。
    - 自檢：每個 profile 一件（先 chat 後預設），記在夜間工作區、功能 `hermes_selfcheck`；bot 工具那一項叫的是回一組通關碼的假工具、不碰資料；一個版本只自動跑一次、開跑前先寫紀錄，沒檢查成的最多再試一次，一天最多自動開始兩次；夜間與維護時段前後、Claude 關著或連不上、錢不夠時先不跑。版本從 `/health` 讀（不用金鑰），另讀 Hermes 自己的狀態檔的 `code_sha` 認同版號重建的映像（讀不到就只看版號）。Hermes 連續 15 分鐘連不上私訊群主一次。
    - 升級腳本：檢查（時段、bot 與 search-mcp 在不在、有沒有工作在跑、空間）→ 先 pull（Hermes 照跑）→ 映像沒變就停 → 替舊映像加標籤 → 停 Hermes → 整個 `data/hermes` 打包 → `up -d --no-deps hermes` → 等起來 → 印新舊版本與退回步驟（存成 `ROLLBACK.txt`；退回時 `data/hermes` 這個資料夾本身要留著，bot 掛著它）。備份失敗就把舊容器起回來。
  - 主 agent 自己定的（不問）：實作在 HEAD 的乾淨副本做、每步存成 patch，全部做完才一次套進主目錄、群主重啟一次（轉送端點決定記誰的帳，不能讓中途的重啟載到改一半的）；升級備份放 `data/hermes-upgrade/<時間>/`（裡面有 Hermes 的金鑰，`data/backups/` 的約定是不放金鑰、Windows 會來取）；`active_agents` 在 API 工作中會升（12-03 18:42 一題 /askai 高階期間是 2、結束回 0），升級檢查照讀 Hermes 這個數字，大於 0 就是有工作在跑。
  - 跟群主先前聽到的不同：自檢一次約 6～10 美分（先前說 1～3 美分；預設 profile 那件會帶整份身分檔與技能索引，一個請求一萬多 token），上限 0.30 美元；主機沒裝 `make`（現有的 `make test` 在主機也跑不了），所以升級指令的本體要是一支 python 腳本、Makefile 只留一行轉呼叫。
  - 進度（12-03 晚）：第 1～6 步在 scratchpad `hermes_upgrade/work/` 各自一個 commit（標籤 `step1`～`step6`，審查後的修正是接在後面的 commit），子 agent 的報告在同資料夾 `result16/`。審查後跟規格不同的地方：巢狀太深的本文當成讀不懂（原本會回 500）；標頭提醒的文字只說「照題目認到了」、不說有沒有扣到錢（提醒發在總開關等檢查之前）；讀不懂的第一個請求不算「內容對不上」；值被兩件工作共用的警告每件工作只記一行；剛結束滿一小時的工作留下的值當成新的；叫過的工具只記長得像工具名稱的字；`session_listed` 回 True／False／None（清單沒讀到底或讀不懂是 None）；`health()` 一律不帶金鑰。主 agent 另外定的：壓縮對話那種請求（一則、沒帶工具）要這件工作已經叫過工具才認（Hermes 只在叫過工具之後才壓縮）。已知、沒改的：Hermes 讓幾個 session 共用一個標頭值時，帶著自己學到的值與原題的請求即使工具呼叫 id 對不上也會認；工作結束後一小時內，帶它的值、對不到任何工作的請求安靜地拒絕、不通知；題目裡有落單的代理字元時轉送端點會回 500（原本就有，不扣錢）。第 7～13 步與 `@` 的擋法照 HU-Q4 甲、HU-Q5 甲、HU-Q6 甲先在副本做，群主選別的再改：自檢搬進 `hermes_jobs.py` 是搬位置，開關預設是一個字，擋法是獨立的一個 commit 可以拿掉。自檢的題目裡會放一個無害的 `@folder:workspace`，每次升版自檢順便驗「題目原樣送到」，擋法被新版 Hermes 繞過時報告會講。
  - 進度（12-03 深夜）：第 7～13 步與防 `@` 展開都在暫存副本做完、審查過、修過。兩條線併在 scratchpad `hermes_upgrade/work` 的 `integrated` 分支（HEAD `8af7a02`、tree `0c0a08e6b3ccf9ba1b25528151071ca8a0724f50`，62 個 commit、27 個檔 +8928/−109）；完整測試 4,958 個全過（skipped 5）、gate 152 個過。**scratchpad 在 tmpfs、重開機會消失**，另存一份在 `~/.claude/projects/-home-jason-discord/01b975eb-9de4-421d-a74f-55bc55de8928/saved/`（`hermes_upgrade_work.bundle` 可 `git clone`，另有 `spec.md`、`at_refs.md`、各子 agent 的報告 `result713/`）。
    - 主 agent 的決定：① 自檢有一輪什麼都沒驗到時，不蓋掉同一個 build 先前驗過的結果、不解除還掛著的失敗警報（跟規格字面不同，兩個審查都要求）；② 拉了新映像但沒換上就停下來時只印警告（這時跑 `docker compose up -d` 會直接換上、沒有備份），不把 `stable` 標籤改回舊映像；③ 重新起舊容器用規格寫的 `docker compose start hermes`；④ 審查說「問 bot 忙碌時段的那個行程會搶 log 檔」，實測那個行程沒掛任何 log 輸出，不成立。
    - 核對過：Makefile 用 hermes 容器裡的 `make -n` 印過七種組合（`FORCE=1` 才帶 `--force`、`DRY` 有值就 `--dry-run`）。還沒做：升級指令的 `check` 與 `--dry-run` 要等程式進了主目錄才跑得了（它會問 bot 裡的自檢模組，現在主目錄沒有）；真的自檢與真的升級由群主第一次跑。
    - 進 repo 前還要做：每一步切成一個 commit（修正的 commit 併回各自那一步、每個前綴測試要過）；小修兩處（「連不上 Hermes（連不上（X））」重複的字、文件那一步要補的四項：圖片網址只收 data URL、`recover()` 不帶參數、沒驗到的那輪用 `selfcheck_skipped`、`HERMES_AT_NOTE`）。
    - 已知的限制（不修、記著）：開關關著又有失敗警報掛著時，那一列顯示「自檢關著」、重測解不掉警報；Hermes 讀不到版本時那一列看不到手動自檢的結果；結果存不進狀態檔時之後顯示成「開始過但沒有結果」；對話工作的規則多一段「@ 後面的空白是傳送時加的」（提示詞有變，第一次會重讀一次快取）。
    - 殘留：bot 容器 `/tmp` 有約 1 GB 的測試副本（`hu_*` 資料夾），子 agent 不准刪、主 agent 也沒動，重建容器時會清掉。
  - **未定案（12-03 問群主）**
    - HU-Q4 新檔：甲、自檢放新模組 `src/services/hermes_selfcheck.py`＋`src/test/test_hermes_selfcheck.py`，升級腳本 `src/scripts/hermes_upgrade.py`＋`src/test/test_hermes_upgrade.py`（照 `backup_daily.py` 的寫法、可測），另有 bot 自己寫的 `settings/runtime/hermes_selfcheck.json` 與群主跑升級時產生的 `data/hermes-upgrade/`（建議）；乙、自檢塞進 `hermes_jobs.py`（會到約 1,250 行）、升級寫成 Makefile 裡的 shell（要先裝 make、測試涵蓋不到）。卡第 7～13 步。
    - HU-Q5 自動自檢上線時的預設：甲、新開關 `hermes_selfcheck_mode` 預設 `manual`，重啟後群主先按一次「Hermes 自檢」看結果，沒問題再把開關改成 `auto`（建議：第一次跑新寫的付費流程時有人在看；也合乎開關預設在安全那邊的慣例）；乙、預設 `auto`，重啟後約 15 分鐘自己跑第一次。
    - HU-Q6 Hermes 會展開題目裡的 `@file:`、`@folder:`、`@git:`、`@url:`、`@diff`、`@staged`。**12-03 查完（只讀原始碼與設定、主 agent 核對過關鍵那幾段，沒實跑；細節在 scratchpad `hermes_upgrade/at_refs.md`）：是真的。**兩個 profile 的每一件 `POST /v1/runs` 文字題目都會經過展開，沒有設定能關，題目裡完全沒有 `@` 才跳過。帶圖的題目也會展開（檔照讀、網址照抓），但交給模型的是原本那份，展開的字不會到 Claude。讀得到的範圍是 Hermes 的資料夾（主機的 `data/hermes/`）：`.env` 與金鑰檔擋掉、資料庫只給檔名與大小；`config.yaml`、身分檔、文字 log 讀得到（`agent.log` 有每件工作題目的前 80 個字，乾爹串的也在）。`@url:` 會把網址交給第三方的抽內文服務去抓，繞過 bot 對出網的群友名字檢查。`@diff`、`@staged` 只會接上幾 KB 的 git 用法說明。附上的字每一輪都算在發問者那件的預算；附上之後第一則 user 訊息跟 bot 送的不再相等（照內容認工作會認不到）。過去的 log（bot 約 17 萬行提示詞、Hermes 全部 log）沒出現過。bot 自己寫的 `@名字#尾碼` 只有名字剛好是 `diff`、`staged` 或以 `file:` 這類開頭才會中；故意的話任何群友打一行就行（聊天行原樣進題目）。建議的擋法：`HermesJobs.run` 檢查完題目之後、登記工作之前，把「前面不是英數底線斜線、後面接英文字母」的 `@` 後面加一個半形空白（不照 Hermes 現在的種類清單寫，之後多了種類也擋得到；中文名字、email、`youtube.com/@name` 不動；提示詞 log 約 430 個 `@` 動到 17 個，都是英文名字的提及）。要放在登記之前：題目指紋照改過的字算，轉送端點才對得上。不用零寬字元（Hermes 自己列為注入記號，之後可能被濾掉）與全形 `＠`（模型照抄進聊天搜尋會查不到）。實作時要查的牽動點：模型把 `@ 名字#尾碼` 抄回答案或工具參數的地方。還沒確認：沒實跑看過（要花一題的錢：群主在自己的 /askai 高階題目裡放 `@folder:workspace`，那個資料夾是空的，再看 `logs/claude_prompt.txt` 有沒有「--- Attached Context ---」；修完同一題再問一次當驗收）、`@url:` 實際由哪家服務抓。選項不變：甲、排進這批、自己一個 commit（建議）；乙、另外排。
- 上傳檔案給琇紫讀、本地做陽春版的檔（12-03 群主提，**討論中、都還沒定案**）。群主要的：/askai 與乾爹串能傳 PDF、投影片這類檔案，本地與線上都讀得懂；做檔現在只有線上，本地也要有陽春版；問要不要造 skill。
  - 查到的現況：/askai 只有一個 `image` 附件參數、程式只認圖；乾爹串的附件只挑圖片（`is_vision_image`）。bot 的映像沒有任何讀寫 PDF、pptx、docx 的套件，也沒有 poppler、LibreOffice、pandoc，沒有中文字型。本地主模型的上下文 65,536 token。Hermes 的 API 只收文字與圖片（`gateway/session_api_media.py` 只認 `image_url`），PDF 原檔送不過 Hermes。現有可重用的：讀圖流程（讀字模型、`ReadBudget`、`image_text_store`）、讀全文的分頁、`safe_fetch`、做檔的開單與交檔（`DocumentOrders`、`DocumentDesk`）、`make_document` 的介面（標題、markdown 內容、格式）。
  - 主 agent 的建議架構：不造 skill（skill 是給有程式執行環境的 agent 的說明加腳本，本地模型沒有沙箱、也不該給）。讀檔＝bot 的程式把檔案變成分頁的文字（PDF 文字層、pptx 每張的字與備忘稿、docx 段落與表格、純文字），本地、線上、Hermes 讀同一份，超過一頁的用「讀下一段」的工具翻；沒有文字層的頁面轉成圖走現有的讀圖流程（第二期）。做檔＝模型只寫 markdown，bot 的程式套固定範本轉成 pptx、docx、pdf（pdf 要在映像放中文字型），跟線上做檔共用同一個工具介面與交檔處。解析外人的檔案放子行程、限時限記憶體限頁數。套件要加、映像要群主重建。
  - 群主追問「讀檔用本地模型做得到嗎」（12-03）：做得到。模型本身（本地、線上都一樣）只吃文字與圖片，PDF、投影片要先轉；線上「能解檔案」是 Anthropic 的伺服器先替你轉好（抽文字、每頁轉成圖）。本地缺的是轉檔的套件與接線，不是模型能力：轉完之後主模型讀文字（上下文 65,536 token）、讀字模型讀頁面圖、主模型也看得到圖。量到的速度（12-03 晚的 log）：主模型讀提示詞每秒約 250～330 token、輸出每秒 18～29 token，所以一頁 6,000 字大約多等 15～25 秒才開始回答，三萬字的整份要一兩分鐘，要分頁。還沒量的：本地讀長文件、表格、圖表的品質；頁面圖一頁要幾秒。主 agent 建議定案前拿一份真的 PDF 實測（要在 scratchpad 裝一個讀 PDF 的套件、佔用線上的主模型幾分鐘），等群主說要不要。
  - **未定案**
    - FU-Q1 線上怎麼讀：甲、跟本地讀同一份抽出來的文字（建議先做）；乙、另做一個付費的讀檔工具，bot 直接把原檔交給 Claude 讀（圖表、掃描檔讀得好，另外算錢，跟做檔一樣不經 Hermes），等甲用過、真的有讀不好的再加。
    - FU-Q2 第一期收哪些檔：甲、PDF、pptx、docx、純文字（txt、md、csv）（建議）；乙、再加 xlsx；舊版 .ppt、.doc 要 LibreOffice（幾百 MB），建議不收。掃描的 PDF 與投影片上的圖放第二期。
    - FU-Q3 誰可以傳檔：甲、/askai 所有群友都可以、本地上限小（先給第一頁、最多再翻幾段），乾爹串與高階上限大（建議）；乙、只給乾爹。
    - FU-Q4 本地陽春做檔給誰：甲、先當乾爹串與 /askai 高階的免費版與備援（Claude 額度用完或做不成時、或乾爹自己選）（建議）；乙、也開給所有群友的本地 /askai，每人每天限幾份。
    - FU-Q5 順序：甲、Hermes 升版這批收完後先做讀檔、再做本地做檔（建議）；乙、先做本地做檔。
  - **12-03 深夜群主定方向：讀檔現在做、先接線上；之後他做了本地工具再換成本地處理。**這一句同時答掉 FU-Q1（線上直接讀原檔，不等本地抽文字）、FU-Q2（他點名 PDF、簡報、Word、Excel，四種都收，另收純文字）、FU-Q3（線上只有乾爹有，所以第一期只有乾爹串與 /askai 高階能讀檔）、FU-Q5（讀檔先做、不等 Hermes 升版那批）。FU-Q4（本地做檔）這批不做、之後再談。
    - 機制：琇紫多一個工具 `read_file(file, ask)`（她說看哪個檔、想知道什麼）；bot 把檔交給「讀檔後端」，後端回一段標了頁碼的文字、有長度上限。對話一律經 Hermes、Hermes 只收文字與圖，原檔放不進對話，所以讀檔跟做檔一樣由 bot 直接打 Anthropic。後端可以一種格式一種格式換：現在全部是線上，之後本地工具做好就換，對話那一側不改；中間也可以「本地轉成文字、線上讀」。bot 的映像不用加套件。
    - 線上後端兩條路（Anthropic 官方文件，12-03 讀的）：PDF 與純文字走 `document` 區塊（PDF 每頁一張圖＋那頁的文字，文字每頁約 1,500～3,000 token、圖最多 1,568 token；一次最多 600 頁，上下文不到 100 萬 token 的模型 100 頁；有密碼的不收）；docx、pptx、xlsx 不能放 `document` 區塊，要經 Files API 上傳、用 `container_upload` 交給程式執行的沙箱（已裝 python-docx、python-pptx、openpyxl、pandas），就是做檔用的那個沙箱。Files API 已不用 beta 標頭、上傳可帶到期時間；沙箱的資料 Anthropic 最多留 30 天。
    - bot 這邊查到的（子 agent 查、主 agent 抽對過）：/askai 只有 `image` 一個附件參數、不是圖片的要等檢索跑完才拒絕而且「思考中」那則沒更新；乾爹串只挑圖，只貼檔不打字的訊息不會被回；`claude_documents.py` 的 `ClaudeFiles` 沒有上傳、`render_guard` 把 `.pdf` 當成圖（讀檔不能照抄）；對話工作整件只有 180 秒（`chat_max_seconds`）、Hermes 對話 `max_turns` 7，工具跑不過這兩個；工具端點的宣告清單寫死在 `discord_bot.py`；授權表的 paid_model 兩個功能都已經給，新工具歸這一類就不用改授權表，但 Hermes 的 `config.yaml` 要加條目（先重啟 bot 再重啟 hermes）。`config.yaml` 做檔那行的註解「只給乾爹串」已過時。
    - 花費的量級（照 `claude.models` 的價目，Sonnet 5.5 輸入每百萬 token 2 美元）：10 頁 PDF 讀一次約 0.08 美元、30 頁約 0.23 美元；Opus 5.5 是兩倍。每人每期額度 10 美元。
    - 做法：設計簡報在 scratchpad `fileread/brief.md`，design workflow（契約、接線、錢與時限的批評、安全與規則的批評、整併成 `spec.md`）跑完後主 agent 核對、再開實作 workflow，在暫存副本做，使用者答完題才進 repo。子 agent 不打 Anthropic、不花錢；第一次真的讀檔由群主或經他同意才做。
    - **還沒定案，等群主回（每題附建議，先照建議在暫存副本做）**：
      - FR-Q1 新檔案：甲、同意新增兩個模組（讀檔的殼 `src/services/file_reading.py`、線上後端 `src/services/claude_file_reader.py`）、各一份測試、規則檔 `src/settings/prompts/file_read_rules.txt`、手動整合腳本 `src/test/integration/it_claude_file_read.py`（建議：殼與後端分開，之後換本地只加一個後端模組）；乙、全部塞進 `claude_documents.py`（那個檔已經 1,947 行）。
      - FR-Q2 讀檔用哪顆模型：甲、固定 Sonnet 5.5（跟做檔同一顆、價目表已有；30 頁約 0.23 美元）（建議，設定檔可改）；乙、跟著乾爹那一題選的模型（選 Opus 就兩倍）；丙、最便宜的 Haiku 5.5（約四分之一以下，但價目表要群主自己加一列、讀圖表的品質沒實測）。
      - FR-Q3 /askai 怎麼收檔：甲、加一個參數 `file`、原本的 `image` 不動（建議；圖和檔可以同時給）；乙、把 `image` 改成一個什麼都收的附件參數（指令的樣子會變）。不是高階或不是乾爹卻附了檔：一開始就只對本人回一句「讀檔目前只有高階能用」並結束，不白跑檢索。
    - **12-04 群主定案**：FR-Q1 甲（同意新增兩個模組、測試、規則檔、手動整合腳本）、FR-Q2 甲（讀檔固定 Sonnet 5.5、設定檔可改）、FR-Q3 甲（/askai 加參數 `file`、`image` 不動）。**讀檔先只給乾爹；本地做好、穩定之後才開放給所有人。**專案方向：要做成本地與線上通用（後端可換）。
    - 乾爹串檔案越傳越多怎麼辦（12-04 回答群主的）：她不會全部讀。對話裡只放檔案清單（檔名、類型、大小、哪一輪貼的），問題需要哪個才用工具讀哪個，而且是帶著問題去讀；乾爹串一輪只讀最近 40 則訊息（`history_messages`），更早貼的檔不在清單上，要她看就再貼一次。讀到的內容不會自動留到下一輪（下一輪她只看得到自己上一輪的回答），要更細就再讀一次；同一個檔幾分鐘內重讀走 Anthropic 的快取，輸入只算原價的二十分之一。一輪讀幾次、花多少有上限（預設 4 次、1 美元）。業界三種做法：整份放進上下文（簡單、每一輪都重付、放滿就爆）、切段建索引問什麼找什麼（檔多檔大才划算、問「整份的重點」會漏）、給清單讓模型用工具自己讀（寫程式的 agent 都這樣）；試算表多半另外交給程式沙箱算。我們是第三種。
    - 本地讀檔拆成三段（12-04 跟群主說明的）：① 轉檔（檔 → 文字）純程式、吃 CPU、不用顯卡，要在 bot 映像加套件、重建一次；② 讀（本地主模型讀轉好的文字）現在就做得到、只是慢；③ 看圖（掃描的 PDF、投影片上的圖）要把頁面轉成圖再給讀字模型，這段才該等顯卡。① 對線上也有用：Word、簡報、Excel 先在本地轉成文字再交給 Claude 讀，可以不做 Anthropic 沙箱那條（最慢、最貴、資料留 30 天、對話工作 180 秒可能不夠）。
    - **還沒定案，等群主回（每題附建議）**：
      - LF-Q1 Word、簡報、Excel 線上怎麼讀：甲、本地轉成文字再交給 Claude（建議；要加 python-docx、python-pptx、openpyxl、pypdf 四個純 Python 套件、群主重建一次 bot 映像；Anthropic 沙箱那條這批不做）；乙、照原計畫走 Anthropic 沙箱（不用重建映像，但最慢最貴），本地轉檔以後再做。
      - LF-Q2 本地模型讀檔這批接不接：甲、接上（本地轉檔＋本地主模型分頁讀），開關預設關、開了也只給乾爹（建議，符合「先做出來、穩定才開放」）；乙、這批只留接口，等顯卡。掃描檔與投影片上的圖兩種都等顯卡。
      - LF-Q3 乾爹串只貼檔、沒打字：甲、她直接讀、回重點（建議；符合直覺，每個檔花一次讀的錢，受一輪上限管）；乙、先問要看什麼，不花錢。
    - 規格定稿（12-04，scratchpad `fileread/spec.md` 641 行，另存 `~/.claude/projects/-home-jason-discord/01b975eb-9de4-421d-a74f-55bc55de8928/saved/fileread/`）。跟最初的想法不一樣的地方：
      - 工具叫 `read_attachment(file, ask)`（不叫 `read_file`，怕跟 Hermes 內建的檔案工具撞名）；開關 `file_read_mode`、顯示名「讀附檔」、Hermes 條目 `bot_files`：名字都不帶 Claude，之後換本地後端不用改。
      - PDF 與文字檔**不上傳**：內容直接放進請求本文，送出前先打免費的數 token 端點拿到確切的輸入量、估價超過就不送。原因：Anthropic 的數 token 不收上傳後的檔案編號，bot 又沒有套件能數 PDF 頁數，掃頁數會少估（180 頁可能估 0.14、實收約 2 美元）。同一份檔送兩次，所以單檔上限 10 MiB。
      - 一次讀 0.5 美元大約是 36 頁的 PDF，先碰到的是錢不是大小；一輪 1 美元、最多 4 次、240 秒；同時只讓一輪讀檔（`slots` 1，Hermes 同一個條目的呼叫是排隊跑）。有讀檔工具的對話工作壽命 180＋240 秒（兩次直讀就超過 180 秒，超過會變本地接手而讀檔的錢已花）。
      - 錢：一次讀一筆預扣、結算一次；替接著要寫回答的那件對話留整件的預算（跟做檔一樣）；這一輪的額度開始讀之前就佔住、取消時也回寫；取消時等帳寫完。
      - 檔名不進系統提示詞、不給讀檔模型、不當上傳檔名；/askai 的公開回答不貼檔的網址、跟個人額度有關的原因只給本人；回到對話的內容包在每次不同記號的外框裡。開關關著時行為完全不變（只貼檔的訊息照舊不回、不花錢）。
      - 沙箱（Word、簡報、Excel）：送出前估不了價、帳可能比實際少、容器裡那份留 30 天刪不到。這一輪實作不做，等 LF-Q1。
    - 實作中（12-04 00:2x 起）：workflow 做第 1～14 步（重構三步、工具時限、數 token、設定、殼、線上後端、手動整合腳本、工具登記、工具組、乾爹串、/askai、狀態面板），之後四份審查（錢與請求、規格與規則、行為與失敗的話、安全與隱私）、一位修正。副本在 scratchpad `fileread/work`（分支 `fileread`、起點標籤 `fr-base`＝Hermes 升版整併後的 `8af7a02`），PM 的決定在 `fileread/pm_decisions.md`。**疊在 Hermes 升版那批上面**（兩批都改 `llm_commands.py`、`hermes_settings.py`、`hermes_tools.py`、`admin_status.py`），所以進 repo 的順序是 Hermes 那批先、讀檔後，HU-Q4～Q6 要先有答案。夜間工作與維護時段（00:55～02:25、03:55～07:35、07:55～09:35）子 agent 只准跑單一測試檔、最低優先權；守衛、gate、完整測試在時段外補。
    - **12-04 02:3x 重開機後的狀態（以這條為準）**：暫存區是 tmpfs、重開機就清空。還原的來源都在 `~/.claude/projects/-home-jason-discord/01b975eb-9de4-421d-a74f-55bc55de8928/saved/`：`hermes_upgrade_work.bundle`（Hermes 那批，分支 `integrated`＝`8af7a02`）、`fileread_work.bundle`（讀檔，分支 `fileread`：`fr-base` 上一個 commit `c78b846`「steps 1-3」、標籤 `fr-step3`）、`fileread/*.md`（規格、契約、接線、兩份批評、PM 的決定）。還原方法：`git clone <bundle> <資料夾>` 再 checkout 那個分支。讀檔第 4 步起還沒做；審查也還沒做。之後每位子 agent 做完，主 agent 都重做一次 bundle。教訓：長時間的子 agent 工作不要只放在暫存區；一整串的 workflow 遇到每一位都被擋時不會自己停，改成一位一位派。
  - **12-04 03:0x 討論中（群主說先討論，還沒定案）**：
  - **12-04 15:4x 讀檔的位置（以這條為準，取代下面 04:2x 那條）**：`saved/fileread_work.bundle` 的分支 `fileread`，HEAD `bc75a42`，疊在 `lean`（標籤 `fr-base2`＝`79e2a53`）上，約 60 個 commit（`step N:` 與 `step N fix:`，進 repo 前要併成一步一個、訊息改寫，同 `lean` 的做法）。第 1～14 步都做完了，第 15、16 步（Anthropic 沙箱）不做。
  - **12-04 04:2x 讀檔的位置（以這條為準）**：`saved/fileread_work.bundle` 的分支 `fileread`，HEAD `048bb02`（疊在有自檢的 `fr-base` 上；正在改疊到 `lean`，改完起點標籤是 `fr-base2`、改之前的位置留標籤 `fr-before-rebase`）。
    - 已做完：第 1～9 步、step 9b（設定拆成頂層 `file_reading`（`FileReadingConfig`：`routes` 與一輪的上限）與 `claude.reading`（模型、版本、數 token 的放寬、直讀的上限）；殼每次讀、每次問給不給工具都重查表；後端介面 `closed(switch)`、`limits(kind)`、`setup_problems()`、`read(request)`；上限 0 美元的後端只算次數、不佔這一輪的美元）。
    - 錢與請求的審查（`saved/fileread/review_rm.md`）：必改 0、建議 5、小事 6。修掉的：上游收下請求、還沒有任何用量就被取消或這一輪結束時，原本照一般輸入價記（少兩成），改成跟逾時一樣照快取寫入價；上游回 400、413 以外的 4xx 時通知群主（警報 `read_request`）；補了五組測試。重構三步沒改到做檔（舊測試原封不動放到新程式上全過）。
    - 主 agent 定的小事：其他 4xx 回給乾爹「讀檔服務暫時不能用」而不是「這個檔讀不了」；寫到輸出上限卻沒有字回「這個檔處理不完」；送出階段才回的 400 維持現狀（等真的量過）；數 token 回 5xx 會讓全域的 Claude 狀態記成失敗、不改。
    - 群主警報在 `claude_relay` 底下有四把：`read_setup`、`read_ledger`、`read_estimate`、`read_request`。
    - 進行中的 workflow（九個子 agent，一個被權限擋下就整串停）：改疊到 `lean` → step 8 的兩個小修 → step 9c（路線 `{read, convert}`、轉檔元件的介面與登記、讀的後端說得出自己收什麼、路線寫錯在給工具之前就看得出來）→ step 9d（Word、簡報、Excel 的轉檔模組，套件加進 `docker/discord_bot/requirements.txt`）→ 第 10～14 步接線 → 三份審查（模組化與規格、行為與失敗的話、安全與隱私）→ 修正。細節都在 `saved/fileread/pm_decisions.md`。
    - 測試用的三個套件（python-docx 1.2.0、python-pptx 1.0.2、openpyxl 3.1.5，另加 et_xmlfile、XlsxWriter）裝在暫存區 `fileread/pkgs`、同步到 bot 容器的 `/tmp/fr_pkgs`，測試指令加 `-e PYTHONPATH=/tmp/fr_pkgs`；映像沒動。主 agent 在容器裡試過三種格式都寫得出、讀得回。**上線前群主要重建 bot 的映像。**
  - **12-04 04:0x 定案**：HU-Q6 甲（擋 `@` 展開，`lean` 上那兩個 commit 留著）。Hermes 那批（HU-Q1～Q7）題目全部答完：照內容認工作、擋 `@`、升級指令進 repo，自檢不進。三個新檔（`src/scripts/hermes_upgrade.py`、`src/test/test_hermes_upgrade.py`、`src/test/test_time_settings.py`）問過兩次群主沒回，照建議放。**還沒套進主目錄、還沒 commit**：要等群主說、而且避開 04:00～07:30（套完要重啟 discord-bot 一次才生效）。
  - **12-04 03:5x 定案：LD-Q2＝先做本地轉檔。**Word、簡報、Excel 在 bot 這邊用現成套件（python-docx、python-pptx、openpyxl）轉成分頁文字；轉好之後的去處用設定決定：現在交給 Claude 讀（走讀文字那條路，只算文字的 token），之後換成本地模型讀只改設定。路線從「功能 × 格式 → 後端」再細成兩段 `{convert, read}`；轉檔元件與讀的後端各一張登記表、互不知道對方。PDF 照舊原檔直接給 Claude（看得到圖表）。不做 Anthropic 沙箱。細節在 `saved/fileread/pm_decisions.md` 最後一段。
    - 代價：`docker/discord_bot/requirements.txt` 加三個套件，群主要重建一次 bot 映像（bot 映像現在有 lxml、Pillow、defusedxml，沒有這三個）。映像沒重建前，那三種格式不開、狀態面板講得出缺套件，程式照樣能上線。
    - 外人給的檔在另一個行程裡轉（有時間上限）、先看壓縮檔目錄宣告的大小、輸出有字數上限。簡報的圖不讀、Excel 太大會截掉，都要在結果裡講明。
    - 新檔（進 repo 前跟其他新檔一起給群主點頭）：轉檔元件的模組與它的測試。
    - 排在 step 9b 與錢的修正之後、接線之前做。子 agent 驗證時把三個套件裝在暫存區、同步進容器的 /tmp、用 PYTHONPATH 帶進測試（不動映像）。
  - **12-04 03:4x 狀態（兩批各自的位置，以這條為準）**：
    - Hermes 那批：`saved/hermes_upgrade_work.bundle` 的分支 `lean`（HEAD `79e2a53`，`base` 上 11 個 commit、18 個檔 +3,882／−59）。順序：轉送端點四個（讀本文與認工作的順序、記每件工作的工具編號、照題目認工作、把題目的指紋交給轉送端點）、兩個小修（工具編號不是字串時不比、巢狀太深的回應當成讀不懂）、擋 `@` 兩個（`73c898c`、`3df5a73`，實測可以單獨拿掉、不衝突）、`busy_hours` 搬到時間設定、升級指令、Makefile。commit 訊息已經寫成可以進 repo 的樣子（英文、條列），作者與時間進 repo 時要換。自檢連同只給它用的零件都拿掉了（`grep -rniE "selfcheck|自檢" src Makefile` 是空的）；`integrated` 分支留著原樣。子 agent 跑過相關 10 個測試檔 664 個、守衛 81 個、gate 152 個都過；主 agent 在副本跑完整測試 4,691 個全過（skipped 5）。
    - Hermes 那批的新檔（要群主點頭才進 repo）：`scripts/hermes_upgrade.py`、`scripts/test/test_hermes_upgrade.py`（12-04 HU-Q10 搬到根目錄）、`src/test/test_time_settings.py`（`busy_hours` 的測試，原本沒有這個測試檔）。
    - 讀檔：`saved/fileread_work.bundle` 的分支 `fileread`（HEAD `017bcd0`、標籤 `fr-step9`）：第 1～9 步做完。交接的名字與簽名在 `saved/fileread/notes_steps_1to6.md`、`notes_steps_7to9.md`，PM 的決定（含「後端照設定表切換」）在 `pm_decisions.md`。它現在疊在 `integrated`（有自檢）上面，**接線之前要先改疊到 `lean`**。
    - 進行中：workflow 做「step 9b：功能 × 格式 → 後端的設定表、設定拆成共用與 Claude 自己的兩份」，同時一位審查第 1～9 步的錢與請求，之後一位修正。做完後的順序：改疊到 `lean` → 接線（第 10～14 步）→ 其餘審查（規格與規則、行為與失敗的話、安全與隱私）→ 修正 → 主 agent 跑完整測試。
    - 欠著的：`AGENTS.md` 共用元件表要補（維護時段那列加 `busy_hours`、讀檔一列、工具端點／工具類別幾列）；Hermes 那批的 `spec.md` 第 3 節還寫著自檢（暫存文件，不進 repo）。
  - **12-04 03:3x 定案**：
    - HU-Q7 甲：自檢不進 repo（程式留在 `saved/hermes_upgrade_work.bundle` 的 `integrated` 分支，之後想要再放）。Hermes 那批改成三塊：照內容認工作、擋 `@` 展開（HU-Q6 還沒答，自成 commit、能單獨拿掉）、升級指令（`busy_hours` 搬到 `sys_settings/time_settings.py`、最後幾行改成「升級完自己看這幾樣」）。子 agent 正在同一個副本做分支 `lean`、一步一個 commit、訊息寫成可以直接進 repo 的樣子。HU-Q5 不用答了；HU-Q4 只剩升級指令的兩個新檔（腳本與測試）要群主點頭。讀檔那個分支之後要改疊到 `lean` 上。
    - 給群主的說明檔：`~/.claude/projects/-home-jason-discord/01b975eb-9de4-421d-a74f-55bc55de8928/saved/hermes_flow.md`（一題乾爹的問題怎麼走、對 hermes 容器做了什麼、升級的相容性清單、照內容認工作的流程、`@` 展開、升級怎麼做與升級完看什麼）。不在 repo 裡；他要留的話搬進 `dev/` 前先問。
    - 升級最可能踩到的四項（寫在說明檔第 3 節）：標頭值的算法（這批已處理）；新版多了內建工具組、預設開著，轉送端點會整件拒絕，要把名字加進 `config/hermes/chat/config.yaml` 的 `disabled_toolsets`；chat 設定檔的 `_config_version` 比新版小，Hermes 會想改寫唯讀檔；`@` 展開多認新寫法。資料：新版可能把 `data/hermes` 的格式升上去、舊版讀不回來，升級前一定要備份整個資料夾。
    - 讀檔的方向（群主的話）：不綁定線上或本地；元件要模組化、可重用、不重複造輪子；現在先接線上，之後要能快速切換。主 agent 上一輪把兩條路設計成互不相干是錯的方向，改回「可以互相搭配的元件」：
      - 殼不變（工具、檔案清單、上限、把結果包成外部資料）。後端是照名字登記的外掛，介面一個（`FileBackend`）：回「照問題整理好的一段」（線上的 Claude 直讀）或「整份的分頁文字」（之後的本地轉檔；這種不管是哪顆模型在答都能用，Claude 也可以讀本地轉好的字）。
      - 設定改成「功能 × 格式 → 後端名稱」一張表（熱讀，改了就生效），取代現在的「一種格式一個後端」加「每個功能開放哪些格式」。切換＝改這張表；加後端＝一個模組加一行登記。
      - 設定拆開：跟後端無關的（那張表、次數、大小、秒數、一輪的金額）不放在 `claude.` 底下、類別名不帶 Claude；Claude 後端自己的（模型、直讀的上限、數 token 的寬限）留在 `claude.reading`。
      - 之後開放給非乾爹時要動的：本地後端的模組與登記、那張表加 /askai 一般那一列、工具表的類別（現在歸付費類，只有乾爹的功能拿得到；到時改成本機類、付費的檢查留在 Claude 後端裡）、授權表加那一列。寫進殼的模組說明。
      - 這個改動排在第 7～9 步做完之後當一個小步驟（設定與殼的選法），接線（第 10 步起）照新的做。Anthropic 沙箱不做。
    - LD-Q2 重問（完整版）：本地轉檔還沒做之前，乾爹在乾爹串或 /askai 高階貼了 Word、簡報、Excel 檔，Claude 的 API 不直接收這三種。甲、先不收：她回一句請對方另存成 PDF（Excel 存成 CSV）再貼，等本地轉檔做好，改一行設定就能收（建議）；乙、現在就另做一條「上傳到 Anthropic 的沙箱、讓 Claude 在裡面用程式讀」，馬上能收，但慢、貴、檔案在 Anthropic 留 30 天，本地轉檔做好後這條就沒用了。
    - 群主的要求（原話的意思）：讀檔要區分本地與線上兩條路；本地那條完全不經過 Claude，未來非乾爹也能用。主 agent 先前的 LF-Q1 甲「本地轉成文字再交給 Claude」講的是線上那條的 Word、簡報、Excel 怎麼轉，講得不清楚，被理解成本地也要經過 Claude。
    - 規格跟這個要求不合的地方：設定是「一種格式一個後端」、全伺服器共用（`claude.reading.backends`），沒辦法同時讓乾爹走線上、其他人走本地。要改成「功能 × 格式 → 後端」（功能＝乾爹串、/askai 高階、/askai 一般…）；工具表也要分：線上那條是付費類（`paid_model`）、本地那條是本機類（`local`），一個工具名對不到兩個類別。第 6 步的設定與第 7 步的殼要跟著改（小改），第 10 步以後的接線照新的做。
    - 主 agent 的建議：兩個後端各自獨立、互不呼叫。線上那條（乾爹）：Claude 讀，只收 Anthropic 原生收的 PDF 與文字檔，Word 與簡報請對方另存成 PDF（PDF 還看得到版面與圖）、Excel 另存 CSV；不做 Anthropic 沙箱、也不做「本地轉、線上讀」。本地那條（未來所有人）：bot 自己轉檔、本地主模型讀，不花錢；要加套件、重建映像；開關預設關、授權表先只給乾爹，穩定後改一行開放。
    - LD-Q1 上面這個理解對不對（含：乾爹用一般模式的 /askai 附檔時走本地那條、不花錢）。LD-Q2 線上那條的 Word、簡報、Excel：甲、不收，請對方另存 PDF／CSV（建議）；乙、Anthropic 沙箱；丙、bot 轉成文字再給 Claude。LD-Q3 本地那條這批做到哪：甲、先把接口與「功能 × 格式」的選法做好（假的本地後端測試），本地轉檔與本地讀接著做、開關預設關（建議）；乙、只留接口，等顯卡。（LF-Q1、LF-Q2 被這三題取代；LF-Q3 照舊。）
    - Hermes 升版要不要自檢（群主問）：不一定要。讓「pull、up -d 就能用」成立的是「標頭認不得時照請求內容認工作」（已做完，跟自檢無關）；自檢不會讓升級成功，只是早一點知道壞了。沒有自檢時壞掉的樣子：第一個用到的人那一題改由本地回答並說明、群主收到私訊、狀態面板亮燈，認不出是哪件的請求直接拒絕、不扣錢。自檢的代價：約 1,160 行程式、2,250 行測試、面板那一列與按鈕；它自己也要讀 Hermes 的版本與 session，多一塊會跟著 Hermes 變的東西；跑一次 6～10 美分。主 agent 改口的原因：照內容認工作做完之後，壞掉幾乎都會在第一次真的使用時自己冒出來而且不掉錢。真正不受 Hermes 影響只有不用 Hermes（bot 自己跑 Claude 的工具輪），是大改，現在不建議。
    - HU-Q7 自檢放不放進 repo：甲、不放（建議；程式留在另存的 bundle，之後想要再放；升級指令有兩處接到自檢要改：問忙碌時段的函式搬到時間設定、最後一行提示改掉；升級完群主自己在乾爹串問一題、看狀態面板）；乙、放、預設手動（原方案，不用重工）。選甲的話 HU-Q5 不用答、HU-Q4 只剩升級指令的兩個新檔；HU-Q6（擋 `@` 展開）照舊要答。
    - 12-04 第一次真的升級（0.22.5 → 0.23.6）升完看到的：Hermes 把設定檔的格式從 51 升到 56（改寫了 `data/hermes/config.yaml`，它自己的備份在 `data/hermes/backups/config/`；所以退回舊版一定要連資料一起換回備份）；`managed.yaml` 管的三項沒寫進設定檔（正常）；內建技能更新 18 個、新增 1 個（預設 profile 的提示詞變了，第一次會重讀一次快取）；兩個 profile 用金鑰列模型都通；預設 profile 登記 intel 4 個工具，chat profile 登記 4 個條目 7 個工具（bot_chat、intel、bot_docs、bot_images）；`errors.log` 升級後沒有新錯誤。新版多兩行警告：API 開在 0.0.0.0 而且終端機後端是 local（容器網路內，轉送端點照授權表擋工具，沒改）、pnpm 版本不同步（Hermes 自己的面板，不影響）。還沒驗：轉送端點認不認得新版的工作、新版有沒有多帶內建工具被整件擋下，要等第一題真的送。
    - HU-Q10 兩個 scripts 資料夾（群主問為什麼不放根目錄 `scripts/`、會不會重疊）：根目錄 `scripts/` 兩支是主機開機前的 bash（`init_volumes.sh`、`prepare_host_ipv6.sh`），沒有測試；`src/scripts/` 是 Python，大多在容器裡跑、import 專案模組，另有兩支在主機跑、只用標準庫（`backup_daily.py`、`hermes_upgrade.py`）放這裡是因為測試在容器裡跑、容器只掛 `src/`。重疊在「主機上跑的維運腳本」分在兩邊。甲、不搬，把分法寫進 AGENTS.md（bash 放 `scripts/`、要測試的 Python 放 `src/scripts/`）（建議）；乙、主機跑的 Python 搬到 `scripts/`，要改 compose 把它掛進容器測試才跑得到、要重建容器；丙、bash 搬進 `src/scripts/`，兩支的根目錄算法要改。另：`src/scripts/` 有兩個 10-05 一次性的 SQL 可以搬到 `dev/`（另排）。群主追問測試在跑什麼、一定要容器嗎：測試只用標準庫、假的 docker、暫存目錄，主機也跑得了（12-04 主機 Python 3.14 跑 91 個過、0.9 秒；腳本真正跑在主機的 3.14，完整測試在容器的 3.12）。放進容器的完整測試是為了「每次改動都一定會跑到」與守衛掃得到；建議甲之外在 AGENTS.md 加一句：改了主機跑的腳本，主機上也跑一次它的測試。
    - HU-Q10 第二輪（群主不同意放 `src/`：在主機跑的腳本，測試也該在主機跑；它們正是容器在重啟、不齊全時要用的東西）。主 agent 改口，換了的事實：重查後守衛對這兩支只有「例外」（四條規則的 allowed），沒有在保護它們；真的要容器的只有一個測試（`test_time_settings` 最後一個：升級指令進 bot 容器問時段的那一行，在 bot 的程式上跑得通）；先前講的「完整測試每次都會跑到」是流程問題，收工規則加一行就解決。搬的牽動：兩支腳本與兩份測試、`REPO_ROOT` 的層數、`admin_status.BACKUP_RERUN`（面板與私訊上叫群主補跑的路徑，兩處）、守衛四條 allowed 拿掉、Makefile、AGENTS.md、交接檔與 dev 裡的路徑；主機沒有排程（12-01 起手動），不用改 crontab。新題：HU-Q10 搬不搬（甲、主機跑的搬到根目錄 `scripts/`、測試放 `scripts/test/` 在主機跑，容器裡跑的留 `src/scripts/`（建議）；乙、維持）；HU-Q11 跟 bot 的約定怎麼守（甲、bot 那邊開固定入口 `python -m sys_settings.time_settings`，容器測試守入口、主機測試只比對叫的是它（建議）；乙、不守，靠腳本問不到就停下；丙、主機測試真的 docker exec 問一次、bot 沒在跑就略過）；HU-Q12 Makefile 兩行（甲、拿掉（建議）；乙、留、群主裝 make）；HU-Q13 時機（甲、趁 Hermes 那批還沒 commit，升級指令直接放 `scripts/`，每日備份另一個 commit 搬（建議）；乙、先照現在 commit 再搬）。
    - **12-04 20:1x 定案**：HU-Q10 甲（主機跑的放根目錄 `scripts/`、測試 `scripts/test/` 在主機跑；容器裡跑的留 `src/scripts/`）；HU-Q11 丙（群主問「用 docker exec 進去問不能嗎」：可以，主機測試照升級指令自己組的指令真的進 bot 問一次，不帶 `-it`，bot 沒在跑就略過；容器裡那個約定測試拿掉）；HU-Q12 甲（Makefile 兩行拿掉）；HU-Q13 甲。群主另加：跑的時候要主動跑測試或用參數。主 agent 定的做法：升級指令的 `check`、`upgrade` 先跑自己的測試，沒過就停、`--force` 跳不過，另有 `test` 子指令；每日備份只加 `test` 子指令、不在備份前自動跑（沒人看著時不要因為測試少一天備份，失敗面板會紅），群主要也先跑再改。派 workflow `wf_2f0ad58d-cd0`（實作一個、兩路審查、修正一個）在副本做新分支 `lean2`，產出 `saved/hermes_upgrade_work2.bundle`、`saved/hermes_lean2.patch`；主目錄那份還沒換。
    - **12-04 21:2x 做完、換進主目錄**（還沒 commit）：分支 `lean2`（標籤 `lean2-done`＝`6812e89`），base 上 14 個 commit：前 9 個跟 `lean` 一字不差；升級指令放 `scripts/`（含主機上進 bot 問時段與版本的約定測試）；`check`／`upgrade` 先跑自己的測試（子行程、`-B`、環境變數擋遞迴、`--force` 跳不過）＋`test` 子指令；每日備份搬到 `scripts/`（面板補跑的路徑 `admin_status.BACKUP_RERUN` 跟著改，主機測試守）；每日備份的 `test` 子指令；AGENTS.md（在哪跑就放哪、收工加主機測試指令）。Makefile 回到 base。子 agent：主機 151 個、容器完整 4,569 個（skipped 4）、gate 152、守衛 81 都過；新測試 33 處改壞都紅；兩路審查 must 0。主 agent：主機在副本與主目錄各跑一次 151 個過、`hermes_upgrade.py test` 108 個過；主目錄逐檔跟副本比對一樣；容器跑守衛＋三個動到的檔 150 個過。換之前主目錄的狀態存在 `saved/main_tree_before_lean2_swap.diff`＋`main_tree_untracked_before_lean2_swap.tgz`。實作的子 agent 在改壞的副本下過一次不帶 `--dry-run` 的 `upgrade --force`，被權限擋下、沒執行（就算執行，那份的自我測試也會先擋下）。bot 要重啟後面板上的補跑路徑才會換成新的。
    - HU-Q14 `scripts/` 要不要納入 lint 與型別檢查（搬家附帶的退步：Makefile 的 lint、`.gitlab-ci.yml:19` 的 CI lint 只跑 `ruff check src`，pyproject 的 pyright 是 include=["src"]，每日備份搬出來之後不在範圍裡）：甲、另一個 commit 把三處都加上 `scripts`（建議：兩支只用標準庫，pyright 不會因為缺套件報錯）；乙、不納入，AGENTS.md 寫明。
    - **12-04 21:4x HU-Q14 定案甲、已做**（還沒 commit）：Makefile 的 lint、`.gitlab-ci.yml` 的 CI lint 改成 `ruff check src scripts`，pyright 的 include 加 `scripts`、exclude 加 `scripts/test`（跟 `src/test` 一樣）；副本 `lean2` 多一個 commit `1dcf553 build(lint): …`，補丁與 bundle 重存。主機與容器都沒裝 ruff、pyright，沒跑到；CI 的 lint 本來就紅（RG-Q19）。
    - 群主問「這樣 crontab 是不是就不能弄在容器裡」：跟放哪個資料夾無關，備份一直都在主機跑（要 `docker exec pgvector`、讀好幾個容器的資料、寫 `data/backups`）。BK-Q1 排程放哪：甲、維持手動（12-01 定的；但 12-01 之後一次都沒跑）；乙、主機 crontab（建議：容器全倒也照跑、不用給任何容器 docker 權限，模組說明已有那行）；丙、另開專門備份的容器跑 cron（pg_dump 改走網路、不用 docker socket，換機器時跟著 compose 走；要改寫資料庫那段、新映像、掛載清單要維護）；不建議放 bot 容器（要給 docker socket＝主機 root，bot 重啟或維護時備份也停）。
    - 12-05 00:1x 群主問：不能把 Windows 的資料夾掛進來（他說 SFTP）給容器用嗎。可以，媒體這樣做比「Windows 來拉＋收據」簡單：媒體資料夾整個放在 Windows、掛在原位置，容器照舊看得到，不用清、不用同步、舊檔一直在，TG-Q2、TG-Q3、WN-Q3 就不用答。查過的事實：核心有 vboxsf 模組（`modinfo vboxsf`）；docker 沒開 SELinux 隔離（Security Options 只有 seccomp、cgroupns，容器行程是 spc_t），共用資料夾的檔案標籤擋不到容器；compose 用一般 bind（沒有 :z），docker 的 bind 預設連子掛載一起帶進去，所以掛載要在容器啟動前就在。代價：開機順序（共用資料夾要比 docker 先掛好，不然容器看到底下的空資料夾、新檔寫進虛擬機的磁碟）要群主用 sudo 設；VirtualBox 要加共用資料夾（可能要關一次虛擬機）；第一次把 50 GB 搬過去要停爬蟲、搬完核對再刪本機那份（高風險資料，先問）；共用資料夾的權限、改名蓋檔、大檔讀取速度要先實測；虛擬機刪得到那份，媒體在 Windows 上就只有一份（不是備份）。備份則不建議直接放共用資料夾（虛擬機刪得到全部，違反 11-27）；可以把共用資料夾當收件匣：備份寫完複製一份進去，Windows 排程只搬走有 MANIFEST 的日期資料夾到虛擬機看不到的地方，不用 SSH 金鑰、不用改 sshd。新題：SH-Q1 媒體放哪（甲、整個放 Windows、掛在原位置（建議）；乙、Windows 來拉、虛擬機留 30 天）；SH-Q2 掛法（甲、VirtualBox 共用資料夾（建議：同一台機器、不走網路、不用帳密）；乙、SFTP（sshfs）：Windows 要開 SSH 伺服器、虛擬機存一把進得了 Windows 的金鑰、斷線時讀寫的行程會卡住）；SH-Q3 備份怎麼到 Windows（甲、共用資料夾當收件匣、Windows 排程搬走（建議）；乙、Windows 用 SSH 來拉；丙、`data/backups` 直接放共用資料夾）。WN-Q4（是不是同一顆實體硬碟）還在等。
    - 12-05 00:3x 群主問：如果不依賴共用資料夾呢。主 agent 的整套（不掛任何 Windows 資料夾）：①加大虛擬硬碟，媒體留在原處、不清、不改程式（虛擬硬碟檔本來就在 Windows 那幾 TB 上，只是讓它長更大；虛擬機裡 parted、pvresize、lvextend、xfs_growfs 都在，XFS 可線上擴、只能變大；Windows 那邊改大要關虛擬機，固定大小的硬碟檔或有快照會麻煩）；②Windows 一支排程用 SSH 來拉每日備份＋新的媒體檔（只拉沒有的）；③虛擬機不刪媒體，所以收據、清理程式、缺檔處理都不用做，Windows 那份是多出來的原畫質。代價：虛擬硬碟檔會一直變大（動態配置刪了檔也不會縮），整台虛擬機要複製或備份時比較重。新題：ND-Q1 媒體（甲、加大虛擬硬碟、留原處（建議）；乙、Windows 拉、虛擬機留 30 天；丙、共用資料夾）；ND-Q2 加多少（甲、加 200 GB 到約 350 GB（建議：照每週約 1.5 GB 撐兩年以上，每日備份留 3 份約 14 GB）；乙、加 500 GB；丙、加 100 GB）；ND-Q3 Windows 拉的時候要不要也拉新媒體（甲、要（建議）；乙、只拉備份）；ND-Q4 群主才看得到的事實：虛擬硬碟檔是動態配置還是固定大小、有沒有快照，和 WN-Q4（是不是同一顆實體硬碟）。選了甲，SH、WN 兩組與 TG-Q1～Q3 都不用答；TG-Q4（補掃加日期限制）照樣建議做。
    - **12-05 01:4x 升版造成的錯（discord-18 發現、主 agent 核對成立）**：Hermes 0.23.6 起，chat profile 一個工具都拿不到——`config/hermes/chat/config.yaml:19` 寫 `platform_toolsets.api_server: []`，新版 `/opt/hermes/tools/toolsets.py`（約 986 行，#82010）規定明寫的空清單＝零個工具組、也不併入 MCP；舊版空清單還會併 MCP。影響：乾爹串與 /askai 高階從 12-04 18:44 起沒有情報、聊天搜尋、讀圖、做檔；log 裡升級後還沒有任何 chat- 工作跑過（最後一件 12-04 04:04），所以還沒人碰到。預設 profile 是 [skills, todo]、MCP 照常併入，夜間不受影響。主 agent 升完的核對只看了 MCP 條目連上幾個工具，沒看到 api_server 實際啟用的工具組，漏掉了。另一件：chat 設定檔還寫 `_config_version: 51`（唯讀、沒被遷移），預設 profile 已遷到 56，註解說寫成目前版本 Hermes 才不會想遷移，應該一起改成 56，先查 52～56 的遷移有沒有動到這個檔用的鍵。discord-18 的修法：那行改成明列 `[intel, bot_chat, bot_images, bot_docs]`、註解寫原因；`test_tool_access` 核對 include 那組加守衛（api_server 不能空、要等於 mcp_servers 的條目名）；不能拿掉那行（會走整組預設、剩 stt 這類，轉送端點整件拒絕）；升級腳本升完的檢查加一項 chat 的 platform_toolsets 不能空。上線：改完要 02:20 之後、bot log 出現「已啟動 Hermes 的 bot 工具端點」才重啟 hermes，再送一題一定要查資料的題目驗證。誰來修等群主決定（主 agent 建議歸 Hermes 升版那批，還沒 commit、升級腳本也在這批）；決定前兩個 session 都不動那三個檔。
      - discord-18 補充、主 agent 核對成立：①`_config_version` 可以直接改 56：52～56 的遷移只動瀏覽器設定、clarify 逾時、快取時間、Labs 平台、MoA（`config_migrations.py` 約 1033-1047），chat 設定一個都沒用到（`disabled_toolsets` 裡的 browser 是工具組名、不是設定鍵）；開機遷移只處理預設 profile。②`test_tool_access` 的 `HermesChatConfigTests` 在容器裡一定略過（容器沒掛 `config/`，要 `HERMES_CHAT_CONFIG` 或在 repo 根目錄跑才會跑），所以原本 include 對授權表的核對、和要加的新守衛，收工的容器測試與啟動 gate 都跑不到；主機有 PyYAML 6.0.3。執行時的退路是轉送端點：對話工作的請求少了授權的工具會記 WARNING、連著少 10 分鐘面板「Claude API」標黃，但要等第一件對話工作跑了才看得到。③驗證時 bot log 的「工具=[…]」是叫了哪些、不是給了哪些（12-04 04:04 那題也是空的），要看轉送端點沒記「對話工作的請求少了授權給這件的工具」（`llm_proxy.py` 約 873 行），以及 `data/hermes/profiles/chat/logs/agent.log` 裡那件有 `mcp__` 開頭的工具完成。④註解跟著改：chat 設定第 17 行「只留下面的 MCP 工具」、約 85 行 include 那段補「條目名稱也要列進 platform_toolsets」，AGENTS.md「工具類別與授權」那列同樣補。新題 HF-Q1 守衛放哪才跑得到（甲、compose 把 `config/hermes` 唯讀掛進 discord-bot 並設 `HERMES_CHAT_CONFIG`，原本的 include 核對與新守衛都進容器測試與 gate（建議：順便補上原本一直略過的核對；要群主重建 bot 容器）；乙、放主機測試 `scripts/test`＋升級腳本升完的檢查（主機有 PyYAML，但改設定檔時不會想到跑主機測試）；丙、只靠轉送端點執行時的警告）。
    - 沿路看到、原本就有、不在這批改的三件（另排）：/askai 的圖不合格要等檢索跑完才拒絕、而且「思考中」那則不更新；讀圖工具的逾時設定（300／240 秒）比對話工作壽命（180 秒）長、實際碰不到；做檔開單失敗時把剩多少額度交給對話模型，/askai 高階會在公開頻道講出來。

</details>
