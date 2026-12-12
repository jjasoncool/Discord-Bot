"""Claude 做檔實測：用官方的 pptx、docx、pdf 技能加程式執行，把一份寫死的範例報告做成檔案，量做一份要送幾次、
花多少、多久、成品長怎樣，以及下載、刪除 Anthropic 那份的流程對不對。

架構定位：手動執行的整合測試（`test/integration`，不進啟動 gate）。下層：`services.llm_proxy.ClaudeRelay`（上游網址、
  挑工作區金鑰、連線：bot 轉送打 Anthropic 用的同一份）、`services.claude_usage`（預扣、結算、計價）、
  `services.llm_service.claude_input_tokens`（預扣的輸入估計）、`sys_settings.llm_settings`（Claude 清單與單價）、
  `sys_settings.paths.LOGS_DIR`（產出放哪）。送原始 HTTP、不 import anthropic（全專案只有 `llm.client.anthropic_client` 可以）。

執行（容器內）：
    docker exec -w /app discord-bot python -m test.integration.it_claude_document            # 只印要送的請求，不連網
    docker exec -w /app discord-bot python -m test.integration.it_claude_document --send     # 真的送，會花錢
  `--pdf` 多做一份 PDF；`--only pptx|docx|pdf` 只做一份；`--effort low|medium|high` 指定思考強度（不給＝模型預設）；
  `--max-tokens` 預設 `MAX_TOKENS`、最多 `MAX_TOKENS_CEILING`；`--max-usd` 只能往下調；`--no-cache` 不開自動快取；
  `--tool-version`、`--api-version` 換程式執行工具與 API 的版本，`--beta` 加 anthropic-beta 標頭（第一次送回 400 時照錯誤
  訊息換另一個官方版本或加標頭試）。
  真的送時一份檔最多跑 `DOC_SECONDS` 秒，兩三份加下載可能超過半小時：放背景跑，不要在前景等到被砍。docker exec 沒帶 -t
  不轉送訊號，中斷 docker exec 不會停掉容器裡的行程；開始時會印出行程編號與停止指令（`docker exec discord-bot sh -c
  'kill -INT <行程編號>'`）。INT、TERM、HUP 都會停止送出、刪掉 Anthropic 上的檔、寫完摘要才結束，只送一次就好（清檔途中
  再收到 INT 會直接中斷清檔）；KILL 不會清檔，Anthropic 上做到一半的檔與那一輪的預扣都會留著。

介面：
- `main(argv)`：照參數印出請求（預設）或真的送，回結束碼。
- `build_body(kind, ...)`：一份檔第一次送出的請求本文（模型、技能、工具、提示都在這裡定）。
- `StreamedMessage`：把串流事件接回一則完整的回應（續跑時要原樣送回）。
- `inspect_file(path)`：成品的粗略檢查（頁數、檔案裡指定的中文字型、有沒有混進 Big5 以外的字）。
- `--no-self-check`：題目最後加一段「做完直接存檔交出、不轉圖或渲染檢查」（三種檔都加；題目裡提到轉圖的句子拿掉）；
  它還是要把圖讀進來時（`render_hit`），在那個工具呼叫跑之前就關連線、記 `aborted="render_guard"`、不續跑。
- `--max-steps N`：一份檔最多讓伺服器跑幾步工具（數串流裡 `server_tool_use` 區塊的開頭，續跑接著算），第 N+1 步一開始就關連線、不續跑。
- `--max-usd`：送出前照最壞情況擋；串流中每收完一個區塊再照 `interrupted_usage` 估到目前為止的花費，加上已花的超過就關連線、
  記 `aborted="usd_cap"`、不續跑。

規則：
- 預設只印、不連網、不碰用量帳；真的送要帶 `--send`，而且總開關 `claude_mode` 要是 on、要有群主 id 與乾爹工作區的金鑰。
  `claude_mode` 每次送出前都再查一次，中途關掉就不再送。
- 每份檔續跑最多 `MAX_ROUNDS` 輪、最多 `DOC_SECONDS` 秒，剩不到 `MIN_ROUND_SECONDS` 秒就不開新的一輪；每次送出前照正常路徑
  預扣（乾爹工作區、群主名下、功能 `FEATURE`），累計花費加上這次的估計超過 `--max-usd`（最多 `MAX_USD`）就不送；串流中途
  照估計超過也關連線。關掉之前伺服器已經開始的那一步擋不掉，實際仍可能超過。用量帳寫不進去就不再送。
- 回應裡出現的檔案編號都記下；下載完（或下載失敗）立刻刪掉 Anthropic 那份，刪完再查一次確認不在了。任何例外、Ctrl-C
  都在結束前把還沒刪的刪掉，刪不掉的編號印出來；最後列一次這個工作區在這次開始之後建的檔案，只列、不刪（可能是別處建的）。
- 產出寫在 `LOGS_DIR/claude_document_test/<時間>/`：資料夾 700、檔案 600、不覆寫已有的檔；不寫金鑰與標頭。

例外與決策：
- 用串流：伺服器那邊一次請求會自己跑好幾輪程式，非串流的連線可能好幾分鐘沒有資料，會撞到轉送連線「等下一塊資料」的
  上限；串流中間有 ping。代價是要自己把事件接回完整的回應，接不起來的事件記在那一輪的 `stream_problems`。
- 預設不帶 beta 標頭：官方程式執行頁寫三個工具版本都不用，技能、Files API 也已正式；但內建的 API 說明仍寫要帶
  `code-execution-2025-08-25`，兩邊說法不同，所以留 `--beta` 當備案、不必改程式。
- 輸出上限用完（`max_tokens`）不續跑：這顆模型不收結尾是 assistant 的請求（預填），截斷的區塊（沒有簽章的思考、參數沒寫完的
  工具呼叫）也不能原樣送回，刪掉又算改了歷史；只記下來、印出提示，照提示加大上限或降低思考強度再跑。
- 預扣照最壞情況估：伺服器那邊一次請求最多自己跑 `SERVER_LOOP_ITERATIONS` 輪，每輪都把整段內容重讀一次；開快取時第一輪
  照全價、其餘照快取讀的價，關快取全部照全價；再加每輪新長的內容 `LOOP_INPUT_ALLOWANCE`，而且不低於上一輪實際花的
  （內容只會越來越長）。工具結果裡的圖（標了圖片格式的區塊）照一張圖算，不把 base64 當文字。
- 預扣、結算跟轉送端點同一套：HTTP 錯誤、連線斷掉又沒收到用量都撤銷；收到最後的用量照收到的結算；回應結束了卻沒有用量
  （含送出後被 Ctrl-C）照輸入的估計結算。
- `--no-self-check` 時工具呼叫一收齊參數就照 `render_hit` 比對，不等結果回來：貴的是把圖讀進模型（看圖那一步的快取寫入
  一次約 1～2 美元，之後每一步重讀），結果回來時伺服器可能已經在讀了，再擋就晚了。只擋把圖讀進來的寫法，轉檔本身（soffice
  轉 PDF、montage 拼圖）不擋：不花錢，交件那一步常跟轉檔寫在同一個指令裡，擋了就沒有成品。
- 串流中途也照花費擋，不只靠步數：它不聽話自己去看圖時，一張圖的結果就是幾十萬字元的 base64，之後每一步都重讀，幾步內就能
  花掉好幾美元。看圖的結果收到時伺服器可能已經在跑下一步，那一步的讀取擋不掉，估計裡照讀過一次算。
- 只收到開頭的用量、沒收到最後的（`--max-steps`、`--max-usd` 關掉連線、中途斷線、Ctrl-C）照 `interrupted_usage` 的偏高估計
  結算，那一輪標 `cost_estimated`：開頭的用量只算到伺服器跑的第一步，照它結算會少記好幾步。輸出照上限算，因為思考不串回來
  （只有簽章），看得到的字估不出輸出；串回來的內容每個字元算一個 token，因為看圖的結果是整段 base64，計費約一個字元一個
  token。連線關掉後伺服器那邊是不是立刻停、停在哪，以 Anthropic 後台為準。
- 程式執行容器的時間費不進用量帳（帳裡沒有這一欄）：每個組織每月有免費時數，用完才照時間計價；summary 另列用完時的上限。
- 開自動快取（請求頂層 `cache_control`）：續跑時整段歷史重送，伺服器那邊每一輪也會重讀前面的內容。
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import re
import signal
import sys
import time
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

import aiohttp

from services.claude_usage import (
    SPONSOR, Charge, LedgerError, QuotaExceeded, UsagePart, cost_usd, estimate_usd, get_ledger, part_from_usage,
)
from services.llm_proxy import ClaudeRelay, _classify_upstream
from services.llm_service import claude_input_tokens
from sys_settings import switches
from sys_settings.hermes_settings import HermesSettings
from sys_settings.llm_settings import LLM_RUNTIME_CONFIG_PATH, ClaudeModelPrice, load_llm_runtime_config
from sys_settings.paths import LOGS_DIR
from sys_settings.time_settings import APP_TZ
from utils.discord_members import bot_owner_id

#: 用量帳的功能代號：一看就知道是實測，不跟正式功能混在一起
FEATURE = "doc_build_test"
#: 做檔固定用這一系列，取 Claude 清單上版本最新的一顆
DOC_MODEL_PREFIX = "claude-sonnet-"
#: 官方文件的範例都用這一版；程式執行、技能、Files API 在這一版都不必帶 beta 標頭
API_VERSION = "2026-10-21"
#: 官方列的三個現行版本，第一個是最新的；技能指南的範例用最後一個
TOOL_VERSIONS = ("code_execution_20260521", "code_execution_20260120", "code_execution_20250825")
#: 每份檔最多送幾次（第一次加上 pause_turn 續跑）
MAX_ROUNDS = 8
#: 每份檔最多跑幾秒（只算做檔，下載與刪除另計）：簡報做完還要轉圖自己看一次
DOC_SECONDS = 900
#: 剩下的時間不到這麼多就不開新的一輪：一輪的時限就是剩下的秒數，太短必定中途被切斷，輸入的錢白付
MIN_ROUND_SECONDS = 180
#: 每次請求的輸出上限：伺服器那邊一次請求會跑好幾輪，寫程式、思考都算在同一個上限裡
MAX_TOKENS = 40_000
#: `--max-tokens` 最多能調到多少：官方對長的工具回合建議從這個數起跳，預設不用是為了預扣不要太大
MAX_TOKENS_CEILING = 64_000
#: 這次實測累計最多花幾美元；`--max-usd` 只能往下調
MAX_USD = 2.0
#: 伺服器那邊一次請求最多自己跑幾輪（到了就回 pause_turn）；每輪都把整段內容重讀一次
SERVER_LOOP_ITERATIONS = 10
#: 預扣時另外加的輸入估計：一次請求裡新長出來的內容（技能說明、程式、輸出）在後面幾輪也會被重讀，只看請求本文會估太少
LOOP_INPUT_ALLOWANCE = 150_000
#: 刪掉檔案後隔幾秒再查一次（官方寫刪除後稍待才查不到）
DELETE_CHECK_WAITS = (0.0, 2.0, 5.0, 10.0)
#: 一個檔最多下載多大、一份最多收幾個檔（其餘照樣刪）
MAX_DOWNLOAD_BYTES = 60 * 1024 * 1024
MAX_FILES_PER_DOC = 10
#: 官方價目：程式執行照容器時間計價，每次最少算 5 分鐘；每個組織每月有免費時數，用完才收
CONTAINER_USD_PER_HOUR = 0.05
CONTAINER_MIN_SECONDS = 300
#: 解壓檢查成品時，單一項目超過這個大小就不讀（防壓縮炸彈）
_ZIP_ENTRY_MAX = 30 * 1024 * 1024
_FILE_ID = re.compile(r"^[A-Za-z0-9_-]{1,200}$")
_BETA_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{2,80}$")
_SAFE_NAME = re.compile(r"[^\w.\-]")

KINDS = ("pptx", "docx", "pdf")
OUTPUT_NAMES = {"pptx": "slides.pptx", "docx": "report.docx", "pdf": "report.pdf"}

REPORT = """《浮光列島》2.4 版本「霧港來信」更新整理

一、版本概要
2.4 版本「霧港來信」預計於 2026 年 12 月 18 日上午 11 點開放，更新前會先維護約五小時。本次版本以北方港口城鎮「霧港」為舞台，延續 2.3 版本主線結尾留下的謎題，加入兩名新角色、一張新地圖、三個限時活動，以及多項系統與平衡調整。維護完成後會發放補償，已知問題與預計修正的時間列在本文最後。這也是今年最後一個版本，官方同時公布了新年期間的客服安排：12 月 31 日至 1 月 2 日只處理帳號與付款問題，其他回報會在 1 月 3 日之後依序回覆。

二、新角色
1. 汐音：五星水屬性輔助。隊友施放技能後，她會替全隊加上護盾並回復能量；被動能力可以提高全隊的元素傷害，適合搭配以技能輸出為主的隊伍。卡池在版本前半開放。
2. 柯爾：四星雷屬性近戰，擅長連續攻擊與快速切換。所有玩家都能透過活動「港口委託」免費取得一名。
汐音的專屬武器「潮聲長笛」與角色卡池同時登場，但不是必要的裝備；四星武器「海霧短笛」也能發揮大部分效果，資源有限的玩家不必勉強抽武器。若每天完成任務、活動也全部做完，版本期間大約可以拿到 9,000 顆星晶，約等於 56 抽；想在版本前半抽到汐音的玩家，最好從 2.3 版本後半就開始存。

三、新地圖與主線
新地圖「霧港」分為港口區、舊燈塔與地下水道三個區域，共有 12 個傳送點、40 個寶箱與 9 個隱藏成就。主線第五章「沒有署名的信」開放前兩節，需要冒險等級 30 以上並完成 2.3 版本主線才能進入。地圖上的霧會隨遊戲內時間變濃：濃霧時部分道路會消失，同時出現只有在霧中才看得到的平台，所以有些寶箱要在清晨或傍晚才拿得到，探索前建議先看一下遊戲內的時鐘。

四、活動時程
1. 港口委託：12 月 18 日至 1 月 7 日。每天完成三項委託可以累積信用點數，兌換柯爾、角色升級材料與頭像框。
2. 燈塔謎題：12 月 23 日至 1 月 5 日。共七關解謎，全部完成可以獲得 300 顆星晶與限定名片。
3. 新年煙火祭：12 月 31 日至 1 月 14 日。累積登入七天可以領到一次十連抽所需的抽卡券；另有限時小遊戲排行榜，排行榜獎勵只有稱號，不影響戰力。

五、系統調整
1. 背包上限從 2,000 格提高到 2,500 格。
2. 每日任務新增「一鍵領取」，完成後不必逐項點擊。
3. 體力上限從 240 提高到 260，回復速度不變。
4. 好友支援角色的冷卻時間從 30 分鐘縮短為 20 分鐘。
5. 新增「隊伍預設」功能，每個存檔最多保存 10 組隊伍。

六、平衡性調整
1. 火屬性角色赫拉：大招傷害倍率提高 8%，冷卻時間不變。
2. 風屬性角色諾亞：閃避回復的能量由 6 點下修為 5 點。官方表示這是為了避免高難度副本的隊伍過度集中在風屬性。
3. 深淵挑戰第 10 至 12 層：敵人血量下調約 5%，讓沒有新角色的隊伍也有機會滿星通關。

七、已知問題與補償
目前已知部分手機在霧港的水面反射處會出現畫面閃爍，官方建議暫時把「水面品質」調低一級；舊燈塔的一個寶箱在讀取存檔後可能重複出現，但重複開啟不會再得到獎勵。這兩項預計在下一次小更新修正。維護補償為 300 顆星晶與 60 點體力，12 月 25 日前登入的玩家都會在信箱收到。

八、總結
2.4 版本的重點是新地圖的探索與汐音的輔助能力。新玩家可以先做「港口委託」免費拿到柯爾，再靠「新年煙火祭」的登入獎勵補足抽卡資源；老玩家可以優先完成燈塔謎題與深淵挑戰，這兩項就能拿到本版本大部分的星晶。下一個版本的情報預計在一月底公布，屆時會開放主線第五章的後半段。"""

SYSTEM_PROMPT = ("你是文件排版助理：用容器裡的官方技能，把使用者給的報告做成指定格式的檔案。"
                 "全部用繁體中文（台灣用語），內容照報告，不改數字、日期與名稱，也不加報告裡沒有的事。")

_KIND_PROMPTS = {
    "pptx": (
        "請用 pptx 技能把下面的報告做成 6～8 頁的 16:9 簡報，檔名 {name}。\n"
        "- 第一頁是標題頁，最後一頁是重點整理；中間照報告的段落分頁，每頁 3～5 個重點，不要把整段文字貼上去。"
        "活動時程可以做成表格或時間軸。\n"
        "- 中文字型：每段文字的東亞字型（a:ea）指定「Microsoft JhengHei」，西文字型（a:latin）用「Arial」。"
        "檔案是在使用者的電腦上打開，以檔案裡指定的字型為準{self_check}。\n"
        "- 字不可以超出版面或互相重疊，配色簡潔一致。"
    ),
    "docx": (
        "請用 docx 技能把下面的報告做成一份 A4 直式的 Word 報告，檔名 {name}。\n"
        "- 開頭是報告標題，接著照報告的段落用「標題 1」分節；條列的地方用項目符號或編號，活動時程做成表格（活動、期間、獎勵）。\n"
        "- 中文字型：在樣式裡把東亞字型（w:eastAsia）設成「Microsoft JhengHei」、西文字型（w:ascii、w:hAnsi）設成「Calibri」，"
        "標題與內文都要，不要只設在個別文字上。\n"
        "- 內文約 11 pt、行距約 1.3 倍，頁尾加頁碼。"
    ),
    "pdf": (
        "請用 pdf 技能把下面的報告做成一份 A4 直式的 PDF 報告，檔名 {name}。\n"
        "- 報告標題、照段落分節的小標、條列，活動時程做成表格（活動、期間、獎勵），頁尾加頁碼。\n"
        "- 中文一定要顯示得出來：用容器裡找得到的中文字型並嵌入；找不到就用 reportlab 內建的 "
        "UnicodeCIDFont('MSung-Light')。{self_check}"
    ),
}

#: 題目裡提到轉圖檢查的句子，填進 `{self_check}`；`--no-self-check` 時填空字串：留著會跟最後那段指示互相矛盾，
#: 也等於暗示它轉圖
_SELF_CHECK_PROMPTS = {
    "pptx": "；容器裡沒有這個字型時，轉圖預覽出現方框不代表檔案有錯",
    "pdf": "做完把第一頁轉成圖看一次，確認中文沒有變成方框或空白。",
}

#: `--no-self-check` 接在題目最後：轉圖自己看一次要多跑好幾步，每一步都把整段內容（含看圖的結果）重讀一次
NO_SELF_CHECK_PROMPT = (
    "最後提醒：做完直接存檔交出。不要把投影片或頁面轉成圖片、不要截圖、不要拼圖預覽、不要用任何方式渲染出來檢查；"
    "檔案存好就結束。"
)

_COMMON_PROMPT = (
    "共同要求：\n"
    "- 開始前先執行 `fc-list :lang=zh` 看容器裡有沒有中文字型，再決定怎麼處理字型。\n"
    "- 完成後在同一個 bash 指令裡把成品複製到 $OUTPUT_DIR 並列出該資料夾，例如："
    "cp {name} \"$OUTPUT_DIR/\" && ls -l \"$OUTPUT_DIR\"。$OUTPUT_DIR 只放這一個成品，不放草稿、預覽圖或其他檔案。\n"
    "- 最後用一兩句話說明做了什麼，不用重貼內容。"
)


def task_prompt(kind: str, *, self_check: bool = True) -> str:
    name = OUTPUT_NAMES[kind]
    kind_prompt = _KIND_PROMPTS[kind].format(name=name, self_check=_SELF_CHECK_PROMPTS.get(kind, "") if self_check else "")
    prompt = kind_prompt + "\n\n" + _COMMON_PROMPT.format(name=name) + "\n\n<report>\n" + REPORT + "\n</report>"
    return prompt if self_check else prompt + "\n\n" + NO_SELF_CHECK_PROMPT


def skill_ref(kind: str) -> dict[str, str]:
    """官方技能的 skill_id 就是格式名（pptx、docx、pdf）；版本跟著最新。"""
    return {"type": "anthropic", "skill_id": kind, "version": "latest"}


def build_body(kind: str, *, model: str, tool_version: str, max_tokens: int, effort: Optional[str],
               cache: bool, self_check: bool = True) -> dict[str, Any]:
    """一份檔第一次送出的請求。一次只帶這份檔要用的那個技能：多帶用不到的技能會拖慢。"""
    body: dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "system": [{"type": "text", "text": SYSTEM_PROMPT}],
        "messages": [{"role": "user", "content": [{"type": "text", "text": task_prompt(kind, self_check=self_check)}]}],
        "tools": [{"type": tool_version, "name": "code_execution"}],
        "container": {"skills": [skill_ref(kind)]},
        "stream": True,
    }
    if cache:
        body["cache_control"] = {"type": "ephemeral"}
    if effort:
        body["output_config"] = {"effort": effort}
    return body


def latest_doc_model(prices: Mapping[str, ClaudeModelPrice]) -> Optional[str]:
    """Claude 清單上 `DOC_MODEL_PREFIX` 那一系列版本最新的一顆（名稱後面的數字照數值比）。"""
    best: tuple[tuple[int, ...], str] | None = None
    for name in prices:
        if not name.startswith(DOC_MODEL_PREFIX):
            continue
        parts = name[len(DOC_MODEL_PREFIX):].split("-")
        if not all(part.isdigit() for part in parts):
            continue
        key = tuple(int(part) for part in parts)
        if best is None or key > best[0]:
            best = (key, name)
    return best[1] if best else None


def _inline_images_as_blocks(value: Any) -> Any:
    """工具結果裡標了圖片格式、卻不是 `{"type": "image"}` 的區塊（例如程式執行看圖的結果）換成一個圖區塊，
    `claude_input_tokens` 才會照一張圖算、不把裡面的 base64 照位元組當文字。"""
    if isinstance(value, Mapping):
        if value.get("type") == "image":
            return value
        if (value.get("file_type") == "image" or str(value.get("media_type") or "").startswith("image/")
                or str(value.get("mime_type") or "").startswith("image/")):
            return {"type": "image"}
        return {key: _inline_images_as_blocks(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_inline_images_as_blocks(item) for item in value]
    return value


def input_tokens(body: Mapping[str, Any]) -> int:
    """請求本文的輸入估計（圖照上限算）。"""
    return claude_input_tokens(body.get("system"), _inline_images_as_blocks(body.get("messages")), body.get("tools"))


def request_estimate(body: Mapping[str, Any], model: str, prices: Mapping[str, ClaudeModelPrice], *, cache: bool,
                     floor_usd: float = 0.0) -> float:
    """這次請求預扣多少（照最壞情況，只會估多）：請求本文在伺服器那邊的每一輪都重讀一次（開快取時第一輪照全價、其餘照
    快取讀的價），加上每輪新長的內容，輸出照上限；不低於 `floor_usd`（上一輪實際花的）。"""
    tokens = input_tokens(body)
    price = prices[model]
    reread_ratio = price.cache_read / price.input if cache and price.input > 0 else 1.0
    effective = tokens + math.ceil(tokens * (SERVER_LOOP_ITERATIONS - 1) * reread_ratio) + LOOP_INPUT_ALLOWANCE
    estimate = estimate_usd(model, prices, input_tokens=effective, max_tokens=int(body["max_tokens"]))
    return round(max(estimate, floor_usd), 6)


# ── 串流接回完整的回應 ──

class StreamedMessage:
    """把 Messages API 的串流事件接回一則回應：`message_start` 的外殼與開頭用量、每個區塊的開頭與增量、`message_delta`
    的結束原因、容器與累計用量。伺服器工具的結果整塊在區塊開頭那一則裡；工具參數是好幾段 JSON，區塊結束時才接起來讀。

    提早停的三種上限，碰到就設 `aborted`、之後的事件都不讀，呼叫端照它關連線：
    - `max_steps`：最多讓伺服器開始幾個工具呼叫（`server_tool_use` 區塊）；再多一個開始時設 `"step_cap"`，那個區塊不收（它沒跑）。
    - `render_guard`：每個 `server_tool_use` 區塊收齊參數時照 `render_hit` 比對，要把圖讀進來就設 `"render_guard"`（比對到的記在
      `render_reason`），它的結果不讀。
    - `cost_so_far`＋`usd_left`：每收完一個區塊估一次到目前為止的花費（記在 `estimate_usd`），超過 `usd_left` 設 `"usd_cap"`。"""

    def __init__(self, max_steps: Optional[int] = None, *,
                 cost_so_far: Optional[Callable[["StreamedMessage"], float]] = None,
                 usd_left: Optional[float] = None, render_guard: bool = False) -> None:
        self.message: dict[str, Any] = {}
        self.blocks: dict[int, dict[str, Any]] = {}
        self._json: dict[int, list[str]] = {}
        self.usage: dict[str, Any] = {}
        #: `message_start` 帶的用量（只算到伺服器跑的第一步）：拿不到最後的用量時照它估
        self.start_usage: dict[str, Any] = {}
        self.max_steps = max_steps
        self._cost_so_far = cost_so_far
        self.usd_left = usd_left
        self.render_guard = render_guard
        self.render_reason: Optional[str] = None
        #: 開始過幾個工具呼叫（含碰到上限的那一個）
        self.server_tools = 0
        #: 最近一次估的到目前為止的花費（美元）
        self.estimate_usd: Optional[float] = None
        #: 碰到哪個上限提早停：`step_cap`、`render_guard`、`usd_cap`；沒碰到是 None
        self.aborted: Optional[str] = None
        self.stop_reason: Optional[str] = None
        self.stop_details: Any = None
        self.container: Any = None
        #: 收到 `message_delta`（最後的用量）、收到 `message_stop`（整則結束）
        self.final_usage = False
        self.finished = False
        self.error: Any = None
        self.problems: list[str] = []
        self._buffer = b""

    def feed(self, chunk: bytes) -> None:
        # 接進緩衝之後才換行尾：一個 \r\n 剛好被切在兩塊之間時，分開換會認不出事件分界
        self._buffer = (self._buffer + chunk).replace(b"\r\n", b"\n")
        while b"\n\n" in self._buffer and not self.aborted:
            event, self._buffer = self._buffer.split(b"\n\n", 1)
            data = b"\n".join(line[5:].strip() for line in event.split(b"\n") if line.startswith(b"data:"))
            if not data:
                continue
            try:
                parsed = json.loads(data)
            except ValueError:
                self.problems.append(f"讀不懂的事件：{data[:120]!r}")
                continue
            if isinstance(parsed, dict):
                self._event(parsed)

    def _event(self, data: Mapping[str, Any]) -> None:
        kind = data.get("type")
        if kind == "message_start" and isinstance(data.get("message"), Mapping):
            self.message = dict(data["message"])
            if isinstance(self.message.get("usage"), Mapping):
                self.start_usage = dict(self.message["usage"])
                self.usage.update(self.message["usage"])
            if self.message.get("container"):
                self.container = self.message["container"]
        elif kind == "content_block_start" and isinstance(data.get("index"), int):
            block = data.get("content_block")
            if isinstance(block, Mapping) and block.get("type") == "server_tool_use":
                self.server_tools += 1
                if self.max_steps is not None and self.server_tools > self.max_steps:
                    self.aborted = "step_cap"
                    return
            self.blocks[data["index"]] = dict(block) if isinstance(block, Mapping) else {}
        elif kind == "content_block_delta" and isinstance(data.get("index"), int):
            delta = data.get("delta")
            self._delta(data["index"], delta if isinstance(delta, Mapping) else {})
        elif kind == "content_block_stop" and isinstance(data.get("index"), int):
            self._close(data["index"])
            block = self.blocks.get(data["index"]) or {}
            if self.render_guard and block.get("type") == "server_tool_use":
                self.render_reason = render_hit(block)
                if self.render_reason:
                    self.aborted = "render_guard"
                    return
            if self._cost_so_far is not None and self.usd_left is not None and self.start_usage:
                self.estimate_usd = self._cost_so_far(self)
                if self.estimate_usd > self.usd_left:
                    self.aborted = "usd_cap"
        elif kind == "message_delta":
            delta = data.get("delta") if isinstance(data.get("delta"), Mapping) else {}
            if delta.get("stop_reason"):
                self.stop_reason = str(delta["stop_reason"])
            if delta.get("stop_details") is not None:
                self.stop_details = delta["stop_details"]
            if delta.get("container"):
                self.container = delta["container"]
            if isinstance(data.get("usage"), Mapping):
                self.usage.update(data["usage"])
                self.final_usage = True
        elif kind == "message_stop":
            self.finished = True
        elif kind == "error":
            self.error = data.get("error", data)
        elif kind != "ping":
            self.problems.append(f"不認得的事件 {kind!r}")

    def _delta(self, index: int, delta: Mapping[str, Any]) -> None:
        block = self.blocks.setdefault(index, {})
        kind = delta.get("type")
        if kind == "text_delta":
            block["text"] = str(block.get("text") or "") + str(delta.get("text") or "")
        elif kind == "thinking_delta":
            block["thinking"] = str(block.get("thinking") or "") + str(delta.get("thinking") or "")
        elif kind == "signature_delta":
            block["signature"] = str(block.get("signature") or "") + str(delta.get("signature") or "")
        elif kind == "input_json_delta":
            self._json.setdefault(index, []).append(str(delta.get("partial_json") or ""))
        elif kind == "citations_delta":
            block["citations"] = list(block.get("citations") or []) + [delta.get("citation")]
        else:
            self.problems.append(f"不認得的增量 {kind!r}（區塊 {index}）")

    def _close(self, index: int) -> None:
        parts = self._json.pop(index, None)
        if parts is None:
            return
        text = "".join(parts)
        try:
            self.blocks.setdefault(index, {})["input"] = json.loads(text) if text else {}
        except ValueError:
            self.problems.append(f"區塊 {index} 的工具參數讀不懂：{text[:120]!r}")

    def content(self) -> list[dict[str, Any]]:
        return [self.blocks[index] for index in sorted(self.blocks)]

    def container_id(self) -> Optional[str]:
        if isinstance(self.container, Mapping) and isinstance(self.container.get("id"), str):
            return self.container["id"]
        return self.container if isinstance(self.container, str) else None

    def as_message(self) -> dict[str, Any]:
        """存檔用的整則回應：外殼、結束原因、用量、容器、內容區塊（沒有標頭）。"""
        return {"id": self.message.get("id"), "model": self.message.get("model"), "stop_reason": self.stop_reason,
                "stop_details": self.stop_details, "usage": self.usage, "container": self.container,
                "finished": self.finished, "content": self.content()}


def file_ids_in(content: list[Mapping[str, Any]]) -> list[str]:
    """回應裡工具結果帶的檔案編號（程式執行把 $OUTPUT_DIR 裡的檔交出來時，每個檔一個 `file_id`）。整棵走一遍而不是只看
    官方寫的那一層：結構有變也不會漏掉，漏掉就刪不到。"""
    found: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, Mapping):
            file_id = value.get("file_id")
            if isinstance(file_id, str) and file_id not in found:
                found.append(file_id)
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    for block in content:
        if str(block.get("type") or "").endswith("_tool_result"):
            walk(block.get("content"))
    return found


def tool_calls_in(content: list[Mapping[str, Any]]) -> dict[str, int]:
    """這次回應裡伺服器跑了哪些工具、各幾次。"""
    return dict(Counter(str(block.get("name") or "") for block in content if block.get("type") == "server_tool_use"))


def final_text(content: list[Mapping[str, Any]]) -> str:
    return "".join(str(block.get("text") or "") for block in content if block.get("type") == "text").strip()


#: `--no-self-check` 時擋下「把圖讀進模型」的工具呼叫：text_editor 看這些副檔名的檔，或 bash 指令的同一段裡同時有印出檔案內容的
#: 指令和這些副檔名（不分大小寫、子字串比對）
IMAGE_READ_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".pdf")
IMAGE_DUMP_WORDS = ("base64", "xxd", "od ", "cat ")
#: 「同一段」照換行、;、&&、||、| 切：整個指令一起比會把 `cat > build.py <<'EOF'` 寫腳本、另一行轉出 .pdf 的組檔步驟也擋掉
_SHELL_SEGMENT = re.compile(r"\n|;|&&|\|\||\|")


def render_hit(block: Mapping[str, Any]) -> Optional[str]:
    """這個工具呼叫要把圖讀進模型時，回比對到的是什麼（`view <路徑>`，或 bash 那一段指令）；不是就回 None。"""
    args = block.get("input") if isinstance(block.get("input"), Mapping) else {}
    name = str(block.get("name") or "")
    if name == "text_editor_code_execution" and args.get("command") == "view":
        path = str(args.get("path") or "")
        if path.lower().endswith(IMAGE_READ_SUFFIXES):
            return f"view {path}"
    if name == "bash_code_execution":
        for segment in _SHELL_SEGMENT.split(str(args.get("command") or "").lower()):
            if any(word in segment for word in IMAGE_DUMP_WORDS) and any(s in segment for s in IMAGE_READ_SUFFIXES):
                return f"bash {segment.strip()[:120]}"
    return None


#: 拿不到最後用量時的估計說明，寫進摘要那一輪
ESTIMATED_NOTE = "中斷，花費是估的，以 Anthropic 後台為準"


def interrupted_usage(stream: StreamedMessage, body: Mapping[str, Any], model: str) -> tuple[UsagePart, dict[str, Any]]:
    """沒收到最後的用量時，這次請求的偏高估計與算法的數字。
    - 伺服器跑了幾步：開始過的工具呼叫數，或收到的工具結果數加一（每個結果之後模型再跑一步），取大的。
    - 每一步都照 `message_start` 那份（請求本文那段）的輸入、快取讀、快取寫各算一次。
    - 串回來的區塊在之後每一步都被重讀：開快取時第一次照快取寫、其餘照快取讀，關快取時每次照輸入；每個字元算一個 token。
    - 輸出照這次的上限 `max_tokens`。"""
    start = part_from_usage(model, stream.start_usage)
    blocks = stream.content()
    results = [i for i, block in enumerate(blocks) if str(block.get("type") or "").endswith("_tool_result")]
    steps = max(1, stream.server_tools, len(results) + 1)
    cache = "cache_control" in body
    written = reread = uncached = 0
    for index, block in enumerate(blocks):
        # 第 j 個工具結果之後模型再跑一步，那一步重讀它之前（含它）的全部內容
        reads = sum(1 for position in results if position >= index)
        if not reads:
            continue
        chars = len(json.dumps(block, ensure_ascii=False))
        if cache:
            written += chars
            reread += chars * (reads - 1)
        else:
            uncached += chars * reads
    output = max(int(body["max_tokens"]), start.output_tokens)
    part = UsagePart(model, input_tokens=start.input_tokens * steps + uncached,
                     cache_read_tokens=start.cache_read_tokens * steps + reread,
                     cache_write_5m_tokens=start.cache_write_5m_tokens * steps + written,
                     cache_write_1h_tokens=start.cache_write_1h_tokens * steps, output_tokens=output)
    basis = {"steps": steps, "tool_results": len(results),
             "start_tokens": start.input_tokens + start.cache_read_tokens + start.cache_write_5m_tokens
             + start.cache_write_1h_tokens,
             "streamed_chars_written": written, "streamed_chars_reread": reread, "streamed_chars_uncached": uncached,
             "output_tokens_assumed": output}
    return part, basis


# ── 成品檢查 ──

def _cjk_report(text: str) -> dict[str, Any]:
    """中文字數，以及 Big5 以外的中日韓字（多半是混進來的簡體或日文字形）。"""
    cjk = [ch for ch in text if "一" <= ch <= "鿿" or "㐀" <= ch <= "䶿"]
    odd = []
    for ch in cjk:
        try:
            ch.encode("cp950")
        except UnicodeEncodeError:
            if ch not in odd:
                odd.append(ch)
    return {"cjk_chars": len(cjk), "non_big5_chars": "".join(odd[:30])}


def _inspect_office(path: Path, suffix: str) -> dict[str, Any]:
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()

        def read(name: str) -> str:
            info = archive.getinfo(name)
            return "" if info.file_size > _ZIP_ENTRY_MAX else archive.read(name).decode("utf-8", "replace")

        if suffix == ".pptx":
            slides = sorted((n for n in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                            key=lambda n: int(re.findall(r"\d+", n)[-1]))
            slide_xml = "".join(read(n) for n in slides)
            styled = slide_xml + "".join(read(n) for n in names
                                         if re.match(r"ppt/(theme|slideMasters|slideLayouts)/[^/]+\.xml$", n))
            text = "".join(re.findall(r"<a:t>([^<]*)</a:t>", slide_xml))
            return {"slides": len(slides),
                    "ea_fonts": dict(Counter(re.findall(r'<a:ea typeface="([^"]*)"', styled))),
                    "latin_fonts": dict(Counter(re.findall(r'<a:latin typeface="([^"]*)"', styled))),
                    "media": sum(1 for n in names if n.startswith("ppt/media/")), **_cjk_report(text)}
        document = read("word/document.xml") if "word/document.xml" in names else ""
        styles = read("word/styles.xml") if "word/styles.xml" in names else ""
        app = read("docProps/app.xml") if "docProps/app.xml" in names else ""
        pages = re.findall(r"<Pages>(\d+)</Pages>", app)
        text = "".join(re.findall(r"<w:t(?:\s[^>]*)?>([^<]*)</w:t>", document))
        fonts = re.findall(r'<w:rFonts[^>]*\bw:eastAsia="([^"]*)"', document + styles)
        return {"paragraphs": len(re.findall(r"<w:p[\s>]", document)), "tables": document.count("<w:tbl>"),
                "pages_in_app_xml": int(pages[0]) if pages else None,
                "east_asia_fonts": dict(Counter(fonts)),
                "east_asia_theme_fonts": dict(Counter(re.findall(r'\bw:eastAsiaTheme="([^"]*)"', document + styles))),
                "footer_parts": sum(1 for n in names if re.fullmatch(r"word/footer\d*\.xml", n)), **_cjk_report(text)}


def _inspect_pdf(path: Path) -> dict[str, Any]:
    """只照原始位元組粗算：物件串流壓縮過的 PDF 可能數不到頁，數不到就看 summary 裡的大小與自己打開。"""
    data = path.read_bytes()
    fonts = sorted({m.decode("latin-1") for m in re.findall(rb"/BaseFont\s*/([^\s/\[\]<>()]+)", data)})
    return {"pages_rough": len(re.findall(rb"/Type\s*/Page(?![a-zA-Z])", data)), "base_fonts": fonts,
            "embedded_font_files": len(re.findall(rb"/FontFile[23]?\b", data))}


def inspect_file(path: Path) -> dict[str, Any]:
    suffix = path.suffix.lower()
    try:
        if suffix in (".pptx", ".docx"):
            return _inspect_office(path, suffix)
        if suffix == ".pdf":
            return _inspect_pdf(path)
    except (zipfile.BadZipFile, OSError, ValueError, KeyError) as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}
    return {}


# ── 送出、下載、刪除 ──

def _write_private(path: Path, data: bytes) -> None:
    """只給自己讀寫、已存在就不寫（不覆寫任何既有的檔）。"""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


async def _read_capped(resp: aiohttp.ClientResponse, cap: int = 1024 * 1024) -> bytes:
    """讀整份回應、最多 `cap` 位元組（`content.read(n)` 只回緩衝裡現有的，可能只拿到一半）。"""
    chunks: list[bytes] = []
    size = 0
    async for chunk in resp.content.iter_chunked(64 * 1024):
        size += len(chunk)
        if size > cap:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def _error_text(data: bytes) -> str:
    try:
        parsed = json.loads(data)
    except ValueError:
        return data[:300].decode("utf-8", "replace")
    error = parsed.get("error") if isinstance(parsed, dict) else None
    return str(error.get("message") if isinstance(error, dict) else parsed)[:300]


@dataclass
class Run:
    """這次實測的狀態：連線、金鑰、帳、累計花費、還沒刪的檔案編號。"""

    session: aiohttp.ClientSession
    upstream: str
    # 不進 repr：除錯時印出整個狀態也不會帶出金鑰
    api_key: str = field(repr=False)
    api_version: str
    read_timeout: float
    prices: Mapping[str, ClaudeModelPrice]
    max_usd: float
    out_dir: Path
    owner: str
    stamp: str
    betas: tuple[str, ...] = ()
    ledger: Any = field(default_factory=get_ledger)
    spent_usd: float = 0.0
    #: 還沒刪掉的 Anthropic 檔案編號 → 哪一份檔的
    pending: dict[str, str] = field(default_factory=dict)
    deleted: list[str] = field(default_factory=list)
    ledger_broken: bool = False

    def url(self, path: str) -> str:
        return self.upstream.rstrip("/") + path

    def headers(self, *, json_body: bool = False) -> dict[str, str]:
        headers = {"x-api-key": self.api_key, "anthropic-version": self.api_version}
        if self.betas:
            headers["anthropic-beta"] = ",".join(self.betas)
        if json_body:
            headers["content-type"] = "application/json"
        return headers


async def one_round(run: Run, body: dict[str, Any], charge: Charge, record: dict[str, Any],
                    seconds_left: float, *, max_steps: Optional[int] = None,
                    render_guard: bool = False) -> Optional[StreamedMessage]:
    """送一次請求：先預扣、再送、讀完串流、照收到的用量結算，經過寫進 `record`（呼叫端先放進摘要，中途被停也留得住）。
    `max_steps`：這次最多讓伺服器開始幾個工具呼叫，再多一個開始時就關連線、記 `aborted="step_cap"`；每收完一個區塊照
    `interrupted_usage` 估到目前為止的花費，加上 `run.spent_usd` 超過 `run.max_usd` 也關連線、記 `aborted="usd_cap"`；
    `render_guard`：工具呼叫要把圖讀進模型時，在它跑之前關連線、記 `aborted="render_guard"`。
    回接回來的回應；沒送成是 None。"""
    try:
        reservation = await run.ledger.areserve(charge, float(record["estimate_usd"]))
    except QuotaExceeded as exc:
        record.update(ok=False, error_kind="quota", error=exc.describe())
        return None
    except LedgerError as exc:
        run.ledger_broken = True
        record.update(ok=False, error_kind="ledger", error=str(exc)[:300])
        return None
    def cost_so_far(partial: StreamedMessage) -> float:
        # 跟中斷時的結算同一套估法：照請求的模型算（價目表上一定有），不照回應裡的
        return cost_usd([interrupted_usage(partial, body, str(body["model"]))[0]], run.prices)

    spent_before = run.spent_usd
    stream = StreamedMessage(max_steps, cost_so_far=cost_so_far, usd_left=run.max_usd - spent_before,
                             render_guard=render_guard)
    # release＝撤銷（沒送到）、keep＝送到了卻沒收到用量（照輸入估計）、settle＝照收到的用量；
    # 只收到開頭的用量、沒收到最後的，結算前改成 estimate（照 `interrupted_usage`）
    outcome = "release"
    started = time.monotonic()
    timeout = aiohttp.ClientTimeout(total=seconds_left, sock_connect=15, sock_read=run.read_timeout)
    try:
        async with run.session.post(run.url("/v1/messages"), json=body, headers=run.headers(json_body=True),
                                    timeout=timeout) as resp:
            record["status"] = resp.status
            record["request_id"] = resp.headers.get("request-id")
            if resp.status >= 400:
                data = await _read_capped(resp)
                record.update(ok=False, error_kind=_classify_upstream(resp.status, data).kind, error=_error_text(data))
                return None
            outcome = "keep"
            async for chunk in resp.content.iter_any():
                stream.feed(chunk)
                if stream.usage:
                    outcome = "settle"
                if stream.aborted:
                    break
            if stream.aborted:
                # 不讀完就關：再讀下去伺服器那邊會把這一步跑完、接著跑下一步
                resp.close()
        if stream.aborted == "step_cap":
            record.update(ok=False, aborted="step_cap", error_kind="step_cap",
                          error=f"第 {stream.server_tools} 個工具呼叫開始時停（上限 {max_steps} 個），連線已關、不續跑")
        elif stream.aborted == "render_guard":
            record.update(ok=False, aborted="render_guard", error_kind="render_guard",
                          error=f"第 {stream.server_tools} 個工具呼叫要把圖讀進來（{stream.render_reason}），在它跑之前"
                                f"關連線、不續跑")
        elif stream.aborted == "usd_cap":
            record.update(ok=False, aborted="usd_cap", error_kind="usd_cap",
                          error=f"到目前為止估計 {stream.estimate_usd:.4f} 美元，加上已花的 {spent_before:.4f} 超過上限 "
                                f"{run.max_usd}，連線已關、不續跑")
        else:
            record["ok"] = stream.finished and stream.error is None
            if not stream.finished:
                record["error_kind"] = "incomplete_stream"
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        if outcome == "keep" and not stream.usage:
            outcome = "release"
        record.update(ok=False, interrupted=True, error_kind=type(exc).__name__, error=str(exc)[:300])
    finally:
        if outcome == "settle" and not stream.final_usage:
            outcome = "estimate"
        record["seconds"] = round(time.monotonic() - started, 1)
        content = stream.content()
        ids = file_ids_in(content)
        for file_id in ids:
            run.pending.setdefault(file_id, charge.ref or "")
        model = str(stream.message.get("model") or body["model"])
        record.update(stop_reason=stream.stop_reason, container_id=stream.container_id(), file_ids=ids,
                      tool_calls=tool_calls_in(content), usage=dict(stream.usage), final_usage=stream.final_usage)
        if stream.error is not None:
            record.update(ok=False, stream_error=stream.error)
        if stream.problems:
            record["stream_problems"] = stream.problems[:20]
        await _book(run, record, reservation, outcome, model, stream, body)
    return stream


async def _book(run: Run, record: dict[str, Any], reservation: Any, outcome: str, model: str,
                stream: StreamedMessage, body: Mapping[str, Any]) -> None:
    """結算或撤銷這一輪的預扣；帳寫不進去就記下、之後不再送。"""
    record["booked"] = outcome
    parts: list[UsagePart] = []
    try:
        if outcome == "release":
            await run.ledger.arelease(reservation)
            record["cost_usd"] = 0.0
            return
        if outcome == "settle":
            parts = [part_from_usage(model, stream.usage)]
        elif outcome == "estimate":
            part, basis = interrupted_usage(stream, body, model)
            parts = [part]
            record.update(cost_estimated=True, cost_note=ESTIMATED_NOTE, estimate_basis=basis)
        else:
            parts = [UsagePart(model, input_tokens=input_tokens(body))]
        settled = await run.ledger.asettle(reservation, parts)
        record["cost_usd"] = settled.cost_usd
        run.spent_usd += settled.cost_usd
        if settled.notices:
            record["notices"] = [f"{n.scope} {n.ratio:.0%}" for n in settled.notices]
    except LedgerError as exc:
        run.ledger_broken = True
        record["ledger_error"] = str(exc)[:300]
        if outcome in ("settle", "estimate") and parts:
            # 帳沒記到也照價目表算一次，摘要與上限才不會少算
            record["cost_usd"] = cost_usd(parts, run.prices)
            run.spent_usd += record["cost_usd"]


async def make_document(run: Run, doc: dict[str, Any], *, model: str, tool_version: str, max_tokens: int,
                        effort: Optional[str], cache: bool, self_check: bool = True,
                        max_steps: Optional[int] = None) -> None:
    """做一份檔（經過寫進 `doc`，呼叫端先放進摘要）：第一次送出，遇到 pause_turn 就把回應原樣接在後面、帶同一個容器再送，
    直到結束或碰到上限；之後下載、刪除回應裡的檔案。`max_steps` 是整份檔的工具呼叫上限，續跑接著前面的算。"""
    kind = doc["kind"]
    body = build_body(kind, model=model, tool_version=tool_version, max_tokens=max_tokens, effort=effort, cache=cache,
                      self_check=self_check)
    skills = body["container"]["skills"]
    charge = Charge(SPONSOR, FEATURE, user_id=run.owner, ref=f"doctest-{run.stamp}-{kind}")
    doc.update(skills=skills, rounds=[], stop=None)
    started = time.monotonic()
    deadline = started + DOC_SECONDS
    last: Optional[StreamedMessage] = None
    last_cost = 0.0
    steps_done = 0
    try:
        for number in range(1, MAX_ROUNDS + 1):
            left = deadline - time.monotonic()
            if left < MIN_ROUND_SECONDS:
                doc["stop"] = "time_limit"
                break
            if max_steps is not None and steps_done >= max_steps:
                doc["stop"] = "step_cap"
                break
            if run.ledger_broken:
                doc["stop"] = "ledger_broken"
                break
            mode = (await asyncio.to_thread(switches.current)).claude_mode
            if mode != "on":
                doc["stop"] = "claude_mode_off"
                print(f"[{kind}] 總開關 claude_mode 變成 {mode}，不再送", flush=True)
                break
            estimate = request_estimate(body, model, run.prices, cache=cache, floor_usd=last_cost)
            if run.spent_usd + estimate > run.max_usd:
                doc["stop"] = "budget_guard"
                print(f"[{kind}] 已花 {run.spent_usd:.4f}＋這次最多 {estimate:.4f} 會超過 {run.max_usd} 美元，不送", flush=True)
                break
            record: dict[str, Any] = {"round": number, "estimate_usd": estimate}
            doc["rounds"].append(record)
            stream = await one_round(run, body, charge, record, left,
                                     max_steps=None if max_steps is None else max_steps - steps_done,
                                     render_guard=not self_check)
            _print_round(kind, record)
            last_cost = float(record.get("cost_usd") or 0.0)
            if stream is not None:
                steps_done += stream.server_tools
            if stream is not None and stream.blocks:
                last = stream
            if stream is None or not record.get("ok"):
                doc["stop"] = record.get("error_kind") or "incomplete"
                break
            if stream.stop_reason == "max_tokens":
                doc["stop"] = "max_tokens"
                doc["hint"] = (f"輸出上限 {max_tokens} 用完、沒有續跑：沒拿到成品就加大 --max-tokens"
                               f"（最多 {MAX_TOKENS_CEILING}）或加 --effort medium 再跑這一份")
                print(f"[{kind}] {doc['hint']}", flush=True)
                break
            if stream.stop_reason != "pause_turn":
                doc["stop"] = stream.stop_reason or "no_stop_reason"
                break
            container_id = stream.container_id()
            if not container_id:
                doc["stop"] = "pause_turn_without_container"
                break
            # 原樣接回去、不加「繼續」：伺服器看到結尾的工具呼叫就會接著跑；帶同一個容器，前面做到一半的檔才還在
            body["messages"].append({"role": "assistant", "content": stream.content()})
            body["container"] = {"id": container_id, "skills": skills}
        else:
            doc["stop"] = "round_limit"
    finally:
        if doc["stop"] is None:
            doc["stop"] = "interrupted"
        doc["seconds"] = round(time.monotonic() - started, 1)
        doc["requests"] = len(doc["rounds"])
        doc["cost_usd"] = round(sum(r.get("cost_usd") or 0.0 for r in doc["rounds"]), 6)
        doc["cost_estimated"] = any(r.get("cost_estimated") for r in doc["rounds"])
        doc["steps"] = steps_done
        doc["containers"] = sorted({r["container_id"] for r in doc["rounds"] if r.get("container_id")})
        if last is not None:
            doc["final_text"] = final_text(last.content())[:2000]
            path = run.out_dir / f"last_response_{kind}.json"
            payload = json.dumps(last.as_message(), ensure_ascii=False, indent=2).encode("utf-8")
            await asyncio.to_thread(_write_private, path, payload)
            doc["last_response_file"] = path.name
    ids = [fid for fid, ref in run.pending.items() if ref == charge.ref]
    doc["files"] = []
    for index, fid in enumerate(ids):
        doc["files"].append(await fetch_and_delete(run, kind, fid, index, download=index < MAX_FILES_PER_DOC))


async def fetch_and_delete(run: Run, kind: str, file_id: str, index: int, *, download: bool) -> dict[str, Any]:
    """一個檔：讀資料、下載存檔、檢查，然後不論前面成不成功都刪掉 Anthropic 那份。"""
    entry: dict[str, Any] = {"file_id": file_id}
    try:
        if not _FILE_ID.match(file_id):
            entry["error"] = "檔案編號的格式不對，不下載"
        else:
            await _download(run, kind, file_id, index, entry, download=download)
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as exc:
        entry["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    finally:
        entry["delete"] = await delete_file(run, file_id)
    return entry


async def _download(run: Run, kind: str, file_id: str, index: int, entry: dict[str, Any], *, download: bool) -> None:
    timeout = aiohttp.ClientTimeout(total=300, sock_connect=15, sock_read=60)
    async with run.session.get(run.url(f"/v1/files/{file_id}"), headers=run.headers(), timeout=timeout) as resp:
        data = await _read_capped(resp)
        if resp.status != 200:
            entry["metadata_error"] = f"HTTP {resp.status}：{_error_text(data)}"
            return
    meta = json.loads(data)
    if not isinstance(meta, dict):
        entry["metadata_error"] = "檔案資料不是 JSON 物件"
        return
    entry.update(filename=meta.get("filename"), mime_type=meta.get("mime_type"), size_bytes=meta.get("size_bytes"),
                 downloadable=meta.get("downloadable"), created_at=meta.get("created_at"))
    if not download:
        entry["skipped"] = f"每份最多下載 {MAX_FILES_PER_DOC} 個"
        return
    if meta.get("downloadable") is False:
        entry["skipped"] = "downloadable 是 false"
        return
    chunks: list[bytes] = []
    size = 0
    async with run.session.get(run.url(f"/v1/files/{file_id}/content"), headers=run.headers(),
                               timeout=timeout) as resp:
        entry["content_type"] = resp.headers.get("content-type")
        if resp.status != 200:
            entry["download_error"] = f"HTTP {resp.status}：{_error_text(await _read_capped(resp))}"
            return
        async for chunk in resp.content.iter_chunked(64 * 1024):
            size += len(chunk)
            if size > MAX_DOWNLOAD_BYTES:
                entry["download_error"] = f"超過 {MAX_DOWNLOAD_BYTES // (1024 * 1024)} MB，不存"
                return
            chunks.append(chunk)
    data = b"".join(chunks)
    base = _SAFE_NAME.sub("_", os.path.basename(str(meta.get("filename") or ""))).strip("._") or "file"
    path = run.out_dir / f"{kind}_{index + 1}_{base}"
    await asyncio.to_thread(_write_private, path, data)
    entry.update(saved_as=path.name, saved_bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
    entry["inspect"] = await asyncio.to_thread(inspect_file, path)


async def delete_file(run: Run, file_id: str) -> dict[str, Any]:
    """刪掉 Anthropic 那份，再查確認不在了（查回 404 才算）。找不到也算已經不在。官方寫刪除後稍待才查不到，刪除成功時
    照 `DELETE_CHECK_WAITS` 隔一下再查幾次，避免剛刪完還查得到就誤報刪除失敗。"""
    result: dict[str, Any] = {}
    if not _FILE_ID.match(file_id):
        return {"ok": False, "error": "檔案編號的格式不對，沒有送刪除"}
    timeout = aiohttp.ClientTimeout(total=60, sock_connect=15, sock_read=30)
    try:
        async with run.session.delete(run.url(f"/v1/files/{file_id}"), headers=run.headers(),
                                      timeout=timeout) as resp:
            data = await _read_capped(resp)
            result["status"] = resp.status
            if resp.status < 300:
                try:
                    parsed = json.loads(data)
                    result["response_type"] = parsed.get("type") if isinstance(parsed, dict) else None
                except ValueError:
                    result["response_type"] = None
            else:
                result["error"] = _error_text(data)
        waits = DELETE_CHECK_WAITS if result["status"] < 300 else DELETE_CHECK_WAITS[:1]
        for checks, wait in enumerate(waits, start=1):
            if wait:
                await asyncio.sleep(wait)
            async with run.session.get(run.url(f"/v1/files/{file_id}"), headers=run.headers(),
                                       timeout=timeout) as resp:
                result["after_status"] = resp.status
            result["checks"] = checks
            if result["after_status"] == 404:
                break
        result["ok"] = result["after_status"] == 404
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        result.update(ok=False, error=f"{type(exc).__name__}: {str(exc)[:200]}")
    if result.get("ok"):
        run.pending.pop(file_id, None)
        if file_id not in run.deleted:
            run.deleted.append(file_id)
    return result


async def files_since(run: Run, since: datetime) -> list[dict[str, Any]] | str:
    """這個工作區在 `since` 之後建的檔（最新的 100 個裡找）：只列、不刪，別處建的也可能在裡面。"""
    timeout = aiohttp.ClientTimeout(total=60, sock_connect=15, sock_read=30)
    try:
        async with run.session.get(run.url("/v1/files"), params={"limit": "100"}, headers=run.headers(),
                                   timeout=timeout) as resp:
            data = await _read_capped(resp)
            if resp.status != 200:
                return f"HTTP {resp.status}：{_error_text(data)}"
        parsed = json.loads(data)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
        return f"{type(exc).__name__}: {str(exc)[:200]}"
    listed = parsed.get("data") if isinstance(parsed, dict) else None
    found = []
    for item in listed if isinstance(listed, list) else []:
        if not isinstance(item, dict):
            continue
        try:
            created = datetime.fromisoformat(str(item.get("created_at")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if created >= since:
            found.append({"id": item.get("id"), "filename": item.get("filename"), "created_at": item.get("created_at")})
    return found


# ── 印出與摘要 ──

def _usage_line(usage: Mapping[str, Any]) -> str:
    server = usage.get("server_tool_use") if isinstance(usage.get("server_tool_use"), Mapping) else {}
    return (f"輸入 {usage.get('input_tokens', 0)}、快取讀 {usage.get('cache_read_input_tokens', 0)}、"
            f"快取寫 {usage.get('cache_creation_input_tokens', 0)}、輸出 {usage.get('output_tokens', 0)}、"
            f"程式執行 {server.get('code_execution_requests', 0)} 次")


def _print_round(kind: str, record: Mapping[str, Any]) -> None:
    status = record.get("stop_reason") or record.get("error_kind") or "?"
    print(f"[{kind}] 第 {record['round']} 輪：{status}，{record.get('seconds', 0)} 秒，"
          f"{_usage_line(record.get('usage') or {})}，{record.get('cost_usd', 0):.4f} 美元，"
          f"檔案 {len(record.get('file_ids') or [])} 個", flush=True)
    if record.get("error"):
        print(f"    錯誤：{record['error']}", flush=True)
    if record.get("cost_estimated"):
        print(f"    {record.get('cost_note')}：{json.dumps(record.get('estimate_basis'), ensure_ascii=False)}", flush=True)


def _totals(rounds: list[Mapping[str, Any]]) -> dict[str, int]:
    keys = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
    totals = {key: sum(int((r.get("usage") or {}).get(key) or 0) for r in rounds) for key in keys}
    totals["code_execution_requests"] = sum(
        int(((r.get("usage") or {}).get("server_tool_use") or {}).get("code_execution_requests") or 0) for r in rounds)
    return totals


def _container_upper_usd(doc: Mapping[str, Any]) -> float:
    """這份檔的容器時間費上限（本月免費時數用完時）：每個容器照這份檔跑的總秒數算、最少 5 分鐘。"""
    seconds = max(float(doc.get("seconds") or 0), CONTAINER_MIN_SECONDS)
    return round(len(doc.get("containers") or []) * seconds / 3600 * CONTAINER_USD_PER_HOUR, 6)


def print_summary(summary: Mapping[str, Any]) -> None:
    print("\n==== 摘要 ====")
    for doc in summary.get("documents", []):
        totals = _totals(doc.get("rounds") or [])
        estimated = f"（{ESTIMATED_NOTE}）" if doc.get("cost_estimated") else ""
        print(f"[{doc['kind']}] 結束原因 {doc.get('stop')}，送 {doc.get('requests')} 次，工具呼叫 {doc.get('steps')} 個，"
              f"{doc.get('seconds')} 秒，{doc.get('cost_usd', 0):.4f} 美元{estimated}"
              f"（容器時間費上限 {_container_upper_usd(doc):.4f}）")
        print(f"    累計：輸入 {totals['input_tokens']}、快取讀 {totals['cache_read_input_tokens']}、"
              f"快取寫 {totals['cache_creation_input_tokens']}、輸出 {totals['output_tokens']}、"
              f"程式執行 {totals['code_execution_requests']} 次")
        if doc.get("hint"):
            print(f"    提示：{doc['hint']}")
        for item in doc.get("files") or []:
            delete = item.get("delete") or {}
            print(f"    檔案 {item.get('file_id')}：{item.get('filename')}（{item.get('size_bytes')} bytes，"
                  f"{item.get('mime_type')}）存成 {item.get('saved_as')}；刪除 {'成功' if delete.get('ok') else '失敗'}"
                  f"（{delete.get('status')}→{delete.get('after_status')}）")
            if item.get("inspect"):
                print(f"      檢查：{json.dumps(item['inspect'], ensure_ascii=False)}")
            for key in ("error", "metadata_error", "download_error", "skipped"):
                if item.get(key):
                    print(f"      {key}：{item[key]}")
    estimated = "，含估的" if any(d.get("cost_estimated") for d in summary.get("documents", [])) else ""
    print(f"總花費 {summary.get('total_usd', 0):.4f} 美元（上限 {summary.get('max_usd')}{estimated}）")
    if summary.get("leftover_file_ids"):
        print(f"刪不掉的檔案編號：{', '.join(summary['leftover_file_ids'])}")
    since = summary.get("workspace_files_since_start")
    if since:
        print(f"這個工作區在這次開始之後建、還在的檔（只列不刪）：{json.dumps(since, ensure_ascii=False)}")
    print(f"產出：{summary.get('out_dir')}")


# ── 進入點 ──

def _parse(argv: Optional[list[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Claude 做檔實測（預設只印請求，不連網）")
    parser.add_argument("--send", action="store_true", help="真的送出（會花錢）")
    parser.add_argument("--pdf", action="store_true", help="多做一份 PDF")
    parser.add_argument("--only", choices=KINDS, help="只做這一份")
    parser.add_argument("--effort", choices=("low", "medium", "high"), help="思考強度；不給＝模型預設")
    parser.add_argument("--max-tokens", type=int, default=MAX_TOKENS,
                        help=f"每次請求的輸出上限（預設 {MAX_TOKENS}、最多 {MAX_TOKENS_CEILING}）")
    parser.add_argument("--max-usd", type=float, default=MAX_USD, help=f"累計花費上限（最多 {MAX_USD}；串流中途照估計也擋）")
    parser.add_argument("--no-cache", action="store_true", help="不開自動快取")
    parser.add_argument("--no-self-check", action="store_true",
                        help="題目最後叫它做完直接交、不轉圖或渲染檢查；它還是要把圖讀進來時在那一步跑之前關連線")
    parser.add_argument("--max-steps", type=int, metavar="N",
                        help="一份檔最多讓伺服器跑幾個工具呼叫（續跑接著算），第 N+1 個開始時關連線；不給＝不限")
    parser.add_argument("--tool-version", choices=TOOL_VERSIONS, default=TOOL_VERSIONS[0])
    parser.add_argument("--api-version", default=API_VERSION)
    parser.add_argument("--beta", action="append", default=[], metavar="NAME",
                        help="加一個 anthropic-beta 標頭值（可重複）；預設不帶")
    args = parser.parse_args(argv)
    args.max_tokens = max(1024, min(args.max_tokens, MAX_TOKENS_CEILING))
    args.max_usd = max(0.0, min(args.max_usd, MAX_USD))
    if args.max_steps is not None and args.max_steps < 1:
        parser.error("--max-steps 至少 1")
    bad =[name for name in args.beta if not _BETA_NAME.match(name)]
    if bad:
        parser.error(f"--beta 只收小寫英數與連字號：{', '.join(map(repr, bad))}")
    args.beta = tuple(dict.fromkeys(args.beta))
    return args


def _kinds(args: argparse.Namespace) -> list[str]:
    if args.only:
        return [args.only]
    return ["pptx", "docx"] + (["pdf"] if args.pdf else [])


def _private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def _stop_on_signals() -> None:
    """TERM、HUP 照 Ctrl-C 的做法停：取消主程式，讓清檔與結算照常跑完。只取消一次，清檔途中再收到就不理
    （再取消會打斷清檔）；asyncio.run 對 INT 本來就這樣做。"""
    task = asyncio.current_task()
    loop = asyncio.get_running_loop()
    stopping = False

    def stop(name: str) -> None:
        nonlocal stopping
        if stopping or task is None:
            print(f"收到 {name}：正在清檔，請稍候", flush=True)
            return
        stopping = True
        print(f"收到 {name}：停止送出，刪掉 Anthropic 上的檔、寫完摘要再結束", flush=True)
        task.cancel()

    for sig in (signal.SIGTERM, signal.SIGHUP):
        loop.add_signal_handler(sig, stop, sig.name)


async def _run(args: argparse.Namespace, relay: ClaudeRelay, prices: Mapping[str, ClaudeModelPrice],
               model: str) -> int:
    owner = bot_owner_id()
    if not owner:
        print("沒有群主 id（OWNER_ID），花費記不到人，不送")
        return 2
    api_key = relay._workspace_key(SPONSOR)
    if not api_key:
        print("乾爹工作區沒有設金鑰，不送")
        return 2
    if switches.current().claude_mode != "on":
        print(f"總開關 claude_mode 是 {switches.current().claude_mode}，不送")
        return 2
    stamp = datetime.now(APP_TZ).strftime("%Y%m%d-%H%M%S")
    out_dir = Path(LOGS_DIR) / "claude_document_test" / stamp
    _private_dir(out_dir.parent)
    out_dir.mkdir(mode=0o700)
    os.chmod(out_dir, 0o700)
    started_utc = datetime.now(timezone.utc)
    summary: dict[str, Any] = {
        "started_at": datetime.now(APP_TZ).isoformat(), "pid": os.getpid(), "model": model,
        "price": prices[model].model_dump(), "api_version": args.api_version, "tool_version": args.tool_version,
        "betas": list(args.beta), "max_tokens": args.max_tokens, "effort": args.effort, "cache": not args.no_cache,
        "max_usd": args.max_usd, "self_check": not args.no_self_check, "max_steps": args.max_steps,
        "kinds": _kinds(args), "feature": FEATURE, "out_dir": str(out_dir), "documents": [],
    }
    _stop_on_signals()
    print(f"開始：{', '.join(summary['kinds'])}，模型 {model}，產出 {out_dir}", flush=True)
    print(f"行程編號 {os.getpid()}；要停：docker exec discord-bot sh -c 'kill -INT {os.getpid()}'（只送一次）",
          flush=True)
    async with relay._session() as session:
        run = Run(session=session, upstream=relay.settings.relay_upstream, api_key=api_key,
                  api_version=args.api_version, read_timeout=relay.settings.relay_read_timeout_seconds,
                  prices=prices, max_usd=args.max_usd, out_dir=out_dir, owner=str(owner), stamp=stamp,
                  betas=args.beta)
        try:
            for kind in summary["kinds"]:
                doc: dict[str, Any] = {"kind": kind}
                summary["documents"].append(doc)
                await make_document(run, doc, model=model, tool_version=args.tool_version,
                                    max_tokens=args.max_tokens, effort=args.effort, cache=not args.no_cache,
                                    self_check=not args.no_self_check, max_steps=args.max_steps)
                if run.ledger_broken:
                    print("用量帳寫不進去，後面的不送", flush=True)
                    break
                if doc.get("stop") == "claude_mode_off":
                    break
        finally:
            # 例外、Ctrl-C 也要走到這裡：做到一半的檔案留在 Anthropic 會一直佔空間，也沒人知道它在
            for file_id in list(run.pending):
                summary.setdefault("cleanup", []).append({"file_id": file_id, **await delete_file(run, file_id)})
            summary["leftover_file_ids"] = list(run.pending)
            summary["deleted_file_ids"] = run.deleted
            summary["workspace_files_since_start"] = await files_since(run, started_utc)
            summary["total_usd"] = round(run.spent_usd, 6)
            summary["container_fee_upper_usd"] = round(sum(_container_upper_usd(d) for d in summary["documents"]), 6)
            summary["finished_at"] = datetime.now(APP_TZ).isoformat()
            payload = json.dumps(summary, ensure_ascii=False, indent=2).encode("utf-8")
            await asyncio.to_thread(_write_private, out_dir / "summary.json", payload)
            print_summary(summary)
    return 0 if not summary["leftover_file_ids"] else 1


def _dry_run(args: argparse.Namespace, relay: ClaudeRelay, prices: Mapping[str, ClaudeModelPrice], model: str) -> int:
    print("只印出要送的請求（沒有連網、沒有碰用量帳）；真的送要加 --send\n")
    print(f"上游：POST {relay.settings.relay_upstream.rstrip('/')}/v1/messages（串流）")
    beta = f"anthropic-beta: {','.join(args.beta)}" if args.beta else "不帶 anthropic-beta"
    print(f"標頭：x-api-key（乾爹工作區那把，不印）、anthropic-version: {args.api_version}、content-type；{beta}")
    print(f"乾爹工作區金鑰：{'有' if relay._workspace_key(SPONSOR) else '沒有'}；群主 id：{'有' if bot_owner_id() else '沒有'}；"
          f"claude_mode：{switches.current().claude_mode}")
    print(f"模型：{model}（單價 {json.dumps(prices[model].model_dump())}，每百萬 token 美元）")
    print(f"每份續跑最多 {MAX_ROUNDS} 輪、{DOC_SECONDS} 秒（剩不到 {MIN_ROUND_SECONDS} 秒不開新的一輪）；"
          f"累計上限 {args.max_usd} 美元（送出前查一次、串流中每收完一個區塊照估計再查）；記帳功能 {FEATURE}")
    steps = (f"每份最多 {args.max_steps} 個工具呼叫，第 {args.max_steps + 1} 個開始時關連線、不續跑，那一輪的花費照偏高估計結算"
             if args.max_steps is not None else "不限（伺服器那邊一次請求最多自己跑 "
             f"{SERVER_LOOP_ITERATIONS} 輪才回 pause_turn）")
    guard = "叫它不要（題目最後那段），工具呼叫要把圖讀進來時在它跑之前關連線" if args.no_self_check else "照原本的題目"
    print(f"工具呼叫上限：{steps}；轉圖自查：{guard}")
    print(f"產出會寫到：{Path(LOGS_DIR) / 'claude_document_test' / '<YYYYmmdd-HHMMSS>'}")
    for kind in _kinds(args):
        body = build_body(kind, model=model, tool_version=args.tool_version, max_tokens=args.max_tokens,
                          effort=args.effort, cache=not args.no_cache, self_check=not args.no_self_check)
        estimate = request_estimate(body, model, prices, cache=not args.no_cache)
        print(f"\n---- {kind}：第一次送出的本文（第一輪預扣 {estimate:.4f} 美元）----")
        print(json.dumps(body, ensure_ascii=False, indent=2))
    print("\n續跑（stop_reason 是 pause_turn）時：messages 後面接上回應的整段 content（role assistant），"
          "container 換成 {\"id\": <回應的容器 id>, \"skills\": 同上}，其他不變")
    print(f"停在 max_tokens（上限 {args.max_tokens}）不續跑，只印提示")
    print("下載與刪除：GET /v1/files/{id}、GET /v1/files/{id}/content、DELETE /v1/files/{id}，"
          f"刪完隔 {'、'.join(f'{w:g}' for w in DELETE_CHECK_WAITS)} 秒再 GET，查回 404 才算")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    args = _parse(argv)
    prices = load_llm_runtime_config(LLM_RUNTIME_CONFIG_PATH).claude.models
    model = latest_doc_model(prices)
    if model is None:
        print(f"Claude 清單上沒有 {DOC_MODEL_PREFIX} 開頭的模型")
        return 2
    relay = ClaudeRelay(HermesSettings())
    if not args.send:
        return _dry_run(args, relay, prices, model)
    try:
        return asyncio.run(_run(args, relay, prices, model))
    except (KeyboardInterrupt, asyncio.CancelledError):
        # 清檔與摘要已在 _run 的 finally 做完（摘要裡有刪不掉的編號）；這裡只換成結束碼
        print("中途停止", flush=True)
        return 130


if __name__ == "__main__":
    sys.exit(main())
