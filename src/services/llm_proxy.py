"""給 Hermes 用的模型端點：掛在通知伺服器上的 `/v1/models` 與 `/v1/chat/completions`，
驗金鑰、擋模型名、排 GPU 閘門之後把請求原樣轉給 Lemonade；另有線上轉送端點（`ClaudeRelay`）：Hermes 打 Claude、OpenAI
一律經這裡，金鑰、記帳、預算都在 bot。

架構定位：服務層（`services`），不 import discord。上層：`services.notify_server`（把路由掛到它的 aiohttp app）；
插話、/askai（`remote_web_search`）；狀態面板（`probe_keys`）；bot 的工具端點（`services.hermes_tools`：`RELAY_JOBS`、
比對鍵）；做檔（`services.claude_documents`：`note_upstream_error`）。
下層：`services.llm_service`（模型名稱、推 ctx）、`llm.client.http_client`（原樣送出）、
`llm.client.gpu_gate`（閘門）、`llm.retrievers.intel`（請 search-mcp 查網路）、`llm.retrievers.web.tools`（網搜請求的樣子）。

介面：
- `LlmProxy(settings, llm=, client=, gate=)`：`add_routes(app)` 掛兩條路由；`handle_models`、`handle_chat` 是 aiohttp 處理函式。
  閘門前照當下的主模型擋白名單（早點回 400），拿到閘門後再經 `LLMService.gate_model` 決定實際送哪顆。
- `allowed_models()`：目前放行的模型名稱（bot 正在用的主模型，加上固定代稱 `HermesSettings.proxy_model_alias`）；
  `backend_model(name)`：對方給的名字實際要送哪一顆（代稱與真名都是當下的主模型，其他回 None）。
- `ClaudeRelay(settings, jobs=, ledger=, ...)`：`add_routes(app)` 掛 `/{sponsor|nightly}/v1/messages` 與 `/{…}/v1/models`
  （Anthropic 格式，網址決定算哪個工作區）。`owner_id=` 給了群主，群主自己的工作每次送出的請求
  覆寫進 `relay_prompt_log_path`（`prompt_dump(body, job_id=)`：圖不貼 base64、工具只列名稱；別人的工作不寫）。
- `probe_keys(provider, refresh=, pending=)` 用各工作區的金鑰列模型，不送對話。面板重測和每日同步都更新清單，
  待驗收的新版記在 `pending`。認證被拒就暫停那個工作區，暫時連不上或清單沒讀完則保留上次的清單。
- `/openai/{sponsor|nightly}/v1/responses` 只放行登記給 OpenAI 的工作。沿用驗證、工具票與帳務，先用同工作區的
  `/v1/responses/input_tokens` 算長度再預扣，超過標準費率、原生付費工具或外部歷史一律拒絕。只有乾爹的對話可
  依這一題在 bot 登記的格式提供附件工具，透過 MCP 收單，生成費另算。串流在最後才有用量，
  沒有完整帳單就照預扣結算並通知群主。API 金鑰和錯誤原文都不傳回 Hermes。
- `RelayJob`／`RelayJobs`／`RELAY_JOBS`：進行中的 Hermes 工作（工作編號 → 算誰的、放行哪顆模型、預算、已花多少）。
  新模型試答把候選單價綁在單一工作，轉送只接受一次原題，驗收檢查回傳型號、用量與結算。其他工作仍查正式價目表。
  bot 送工作給 Hermes 前登記、結束後拿掉；轉送端點只放行登記過的。標頭帶的值（工作編號或登記的別名）查工作用
  `get(值)`，連 bot 自己的工作編號一起要用 `find(值)`。標頭的值不是登記的那幾個時照題目內容認：`all()`、
  `by_input(文字, 有沒有圖, 工作區, 供應商)`、`learn(工作編號, 值)`／`learned(值)`／`recently_learned(值)`（學到的值）；
  計數 `unknown_requests`（認不出是哪件而拒絕的請求，安靜拒絕的不算）、`shadow_checked`／`shadow_disagreed`
  （照標頭認到時順便用內容比過幾件、幾件對不上）。`RelayJob.recognised`：這件的第一個請求怎麼認到的；
  `content_agrees`：內容比的結果。
- `input_mark(JobSpec.input)` → `InputMark`（題目的指紋：字數、sha256、有沒有圖；讀不出文字回 None、不丟例外），登記
  工作時放進 `RelayJob.input_mark`（`HermesJobs.run` 開的每一件都給）；沒給的那件不靠內容認。
- `HEADER_NOTICES`：標頭的值算不出來時給群主的三種提醒的 key（每個行程各發一次；狀態面板的重測照它回話）。
- `prepare_relay_body(body)`／`relay_betas(raw, binding=)`：轉送前一定做的刪改。
- `note_upstream_error(status, data, workspace, via=)`：Anthropic 回錯時分類、帳號類的通知群主（`via` 寫哪一種請求）、
  記 Claude 狀態；回錯誤種類。轉送端點與做檔共用。
- `CHAT_TOOL_GAPS`（`ChatToolGaps`）：對話工作的請求少了哪些授權給那件的工具、從什麼時候開始少（`current()` → `ToolGap`），
  狀態面板「Claude API」那一項讀。
- `RELAY_JOBS.claim_tool_call(tool, key, max_age=)` → `Claimed`／`Ambiguous`／`NO_MATCH`：bot 的工具端點收到 Hermes 叫的工具時，
  照轉送端點從 Claude 回應記下的呼叫（`RelayJob.tickets`，鍵是 `tool_args_key`）認是哪件工作。
- `tool_args_key(args, keys=)`、`string_params(declarations)`：比對鍵只拿工具宣告裡型別是字串、值也是字串的參數。
- `WebSearchRelay(settings, secret, tickets=, ...)`：`add_routes(app)` 掛 `/websearch/v1/messages`，search-mcp 打付費
  網搜的轉送（開關、每天次數、算誰的見類別說明）；`web_query(body)`、`web_search_body(query, stream=)`：收什麼、送什麼。
- `remote_web_search(charge)`：bot 自己的網搜「去查」那一步（給 `WebSearchTools(search=)`）：請 search-mcp 查，SearXNG
  壞掉時的 付費網搜備援花費記在 `charge`；`WEB_TICKETS`：這種請求登記的號碼牌 → 算誰的。

規則：
- 只認 `Authorization: Bearer <HERMES_API_KEY>`；通知端點的 `X-Notify-Secret` 在這裡無效，反過來也一樣。
- 模型名不是 bot 正在用的那個（或它的固定代稱）一律 400：Lemonade 一次只載得下一顆大模型，放行別的名字等於讓它再載一顆。
  代稱在送出前換成主模型的真名，每個請求現讀：Hermes 的設定寫代稱，換主模型時那邊的模型名稱不用跟著改。換下來的舊真名不再放行。
- 整段回應（含串流）都拿著 GPU 閘門，和插話、/askai 排同一個隊；串流每寫出一塊就續租，租約到期代表卡住、放鎖。
- 不重試、不改請求內容（溫度、思考開關與強度都照對方給的：換了主模型，Hermes 帶的強度新的那顆不收時一樣會失敗）；
  只把代稱換成真名、補 `max_tokens` 上限與串流的 `stream_options.include_usage`。
- 每次請求記一行 `llm_usage`（功能名 hermes），和 bot 自己的請求同一個檔。
- 線上轉送端點：只認 `HERMES_RELAY_KEY`，放在 `x-api-key` 或 `Authorization: Bearer` 都收（Hermes 映像裡的
  anthropic 套件 0.x 送前者、2.x 改送後者，升級後不必改這裡；比對寫法跟網搜轉送同一份）；工作編號在 `relay_job_header`
  （Hermes 的 `session_affinity_header`），是登記的值就照它認，沒帶或不認得時照題目內容認（下一條），認不出是哪件就
  拒絕、不扣任何人的額度，並通知群主（安靜地拒絕的那幾種不通知，見下一條）；模型只放行那件工作選的。
  認到工作之後，log 與群主的除錯檔寫 bot 自己的工作編號，不寫標頭的值（Hermes 帶的多半是別名）。
  拒絕的順序：金鑰不符 → 工作區沒金鑰 → 總開關關著 → 工作剛結束 → 認不得的工作 → 本文太大或不是 JSON → 其餘檢查；
  所以總開關關著時認不得的工作不通知群主，本文讀不懂的錯記在認到的那件上（巢狀太深、解不開的本文也算不是 JSON）。
  送 Claude 前拿掉取樣參數（新模型收到就 400）、快速模式與指定地區（加價）、Anthropic 代連 MCP 與程式執行容器、
  官方換手重試、伺服器端工具（網搜、抓網頁、跑程式：會繞過網搜備援每天的次數與名字檢查；Hermes 也認不得那些回應區塊）；強制
  叫工具改成 auto（新模型收到就 400）；思考是 adaptive（或沒寫）就補「對不上的思考區塊丟掉、不要 400」（新帳號改過
  歷史會被拒，Hermes 壓縮後一定會改到）。不拿 GPU 閘門。
- 認是哪件工作（`ClaudeRelay._resolve`），三條不變的規則：登記的值不會被內容蓋過；學到的值不會蓋過內容；學到的值
  不單獨算數。
  - 標頭的值是登記的（工作編號、登記時算好的別名）就是那件，內容不看；那件一小時內才結束的也不看內容、
    安靜地拒絕（只記一行 INFO、不通知群主、不算進 `unknown_requests`）：那是它收尾中的請求，不改算給題目一樣的別件。
  - 其他的值（Hermes 換了算法、沒帶標頭）照內容：請求的第一則 user 訊息跟同一家同一工作區每件工作的題目指紋比
    （`InputMark.match`：去掉頭尾空白後一字不差；帶圖的題目另外放行 Hermes 接在後面的圖片提示行；不收「包含」，
    認錯比拒絕糟：算錯人的帳、用錯人的頻道權限）。正好一件對得上就是那件，除非標頭的值不是這件學到的、對話裡帶的
    叫工具 id 又沒有一個是這件的（`seen_tool_uses`；多半是題目一樣的另一件還在收尾）；幾件對得上時只認對話裡帶著
    自己叫過的工具的那一件，分不出來就拒絕。認到後把標頭的值記給那件（學到的值）。
    值是這件自己學到的、題目又只對得上這一件時不看叫工具的 id，一個都不是這件的也收：很長的工作只留最新的
    `_SEEN_TOOL_USES_KEPT` 個 id，舊的不在了不能當成別件的。代價：Hermes 讓幾個 session 帶同一個值時，題目一樣的
    另一個 session（bot 已經取消登記的、bot 重啟前留下的）帶著這個值來的請求會算在這件上。
  - 學到的值只當佐證（Hermes 沒保證每個 session 帶不同的值）：題目對不上時，要對話裡有這件叫過的工具，或是壓縮對話的
    那種請求（只有一則 user、不帶工具）而且這件已經收過叫工具的回應、登記中的其他工作（兩個工作區都算）都已經認到，
    才算那件的。Hermes 叫過工具之後才會壓縮對話：還沒叫過工具的工作收到這種請求，是別的 session 的第一個請求。
    同一個值出現在第二件工作上（在跑的、一小時內結束的）就記成共用，之後不拿它認工作。
  - 那件結束後學到的值再記一小時，過了就跟沒看過的值一樣。這一小時內帶著這個值、認不到工作的請求（題目對不上
    任何一件，或對得上一件、叫工具的 id 卻不是它的）一律安靜地拒絕，跟登記的值一樣只記一行 INFO、不通知、不計數；
    幾件題目一樣分不出來的照常通知。多半是那件收尾中的請求，但 Hermes 把同一個值給了新開的工作時，新那件認不到的
    請求也這樣沒聲音地被擋；要等它有一個請求照內容認到、值變成共用，之後才照認不出來的講。
  - 這些都只在記憶體，bot 重啟就忘（剛結束的工作、學到的值、每件叫過的工具 id）。重啟前留下的 session 再打進來時
    跟沒看過的值一樣照內容認：題目對不上進行中的工作就照認不出來的拒絕（會通知群主，不是安靜地拒絕）；題目跟重啟後
    新開的一件一樣時，不帶叫工具 id 的請求分不出來、算在新那件上，帶著 id 的拒絕，除非值已經記給新那件（見上）。
  - 題目原文不留在轉送端點（只留指紋）；這條路的 log 與提醒只寫字數、件數、標頭值的樣子，不寫題目與請求的內容。
  - 給群主的提醒（`HEADER_NOTICES`，每個行程各一次）：學到新的值、沒帶標頭、值不只一件在用；認到那一刻就發，那個
    請求之後還要過總開關、模型、預算，所以提醒只講認到了、帳記在哪件，不講這個請求送出了沒。沒帶標頭、值不只一件
    在用的 log 一件工作最多一行（之後每個請求都一樣）。認不出來而拒絕的每次記一行 WARNING、
    `RelayJobs.unknown_requests` 加一，照原因發警報（沒有對得上的、幾件題目一樣、對話是別件的；同一把警報
    `owner_alerts` 一小時只私訊一次）；安靜拒絕的這三樣都不做。
  - 每件工作的第一個請求照標頭認到時，順便用內容認一次（`RelayJob.content_agrees`），對不上記一行 WARNING（一件最多
    一行）：內容那條路平常用不到，這樣才知道要用的時候通不通。只記，不影響這個請求算誰的。本文讀不懂的那次不比
    （沒有內容可以比，不是認法對不上）。
- 工具照授權表（`sys_settings.tool_access`）把關，每件工作登記時帶這件放行的工具（`RelayJob.allowed_tools`：授權表給的 ∩
  這則開著的功能，Hermes 那邊的名字）：
  - 對話工作（`tool_check="enforce"`，Hermes 對話 profile）：工具表以外的（記憶、技能這類 Hermes 內建的、別的 MCP 條目的）
    整件拒絕、通知群主、記成 `chat_tools` 沒送成；工具表上有、這件不放行的（授權表沒給、這則關掉的功能）轉送前拿掉
    （Hermes 開 run 時不能逐件選工具）。Hermes 替 search-mcp 與 bot 的條目自動加的 resources、prompts 通用工具
    （`_MCP_UTILITY_TOOLS`）也轉送前拿掉，不算工具表以外。反過來這件授權了、請求裡卻沒有的（Hermes 對話設定的 include
    或 platform_toolsets.api_server 少了、或還沒接上那個工具端點）記進 `CHAT_TOOL_GAPS`。只有依賴製檔工具的工作
    在工具未連線時先停，避免收了查證費卻無法開單。規劃階段檢查工具是否在線，不能把開單權限帶上去。
  - 交辦研究、夜間（`tool_check="enforce_default"`，Hermes 預設 profile）：`mcp__` 開頭、這件不放行的（授權表沒給的、
    別的條目的、Hermes 自動加的通用工具）轉送前拿掉；Hermes 內建的只放行 `HermesSettings.default_builtin_tools`（技能、
    待辦），其他的整件拒絕、通知群主、記成 `default_tools` 沒送成（記憶、搜 session 會把一位乾爹的資料帶給別人）。
  - OpenAI 工作一律拿掉外部付費工具。出現工具搜尋的橋接工具時無法事先檢查授權，整件拒絕。
  - Claude 的預設 profile 還開著 Hermes 的工具搜尋時（請求裡有橋接工具 `_BRIDGE_TOOLS`），MCP 工具藏在橋接後面，轉送端點
    要等 Claude 叫了才看得到、擋不在前面：那件改成 `tool_check="record"`，只看 `mcp__` 開頭的（請求帶的、Claude 回應裡
    叫的，含工具搜尋包著的那層），授權表不放行的記一行 log（每件每個工具一次）、不擋，內建的不看；通知群主一次（請他
    關掉工具搜尋），之後有一件沒帶橋接工具就解除，再出現才再通知。照舊跑完比整件拒絕好：設定沒改之前，夜間與交辦研究
    都還要做。內建工具那把警報也是下一件沒問題的請求就解除。
- 有 bot 工具的工作（`RelayJob.tools`，對話）：讀模型的回應時把叫 bot 工具的區塊（`mcp__<tools_mcp_servers 的條目>__<這件
  的工具>`）記成一筆，先記再轉給 Hermes；工具端點收到呼叫時照工具名與參數認領（正好一件才算，不只一件就拒絕，免得用錯人的
  頻道權限）；那個呼叫的結果回到下一個請求時丟掉（`tools_ticket_seconds` 只是保險）。只讀回應、不讀請求裡的歷史。
  比對只拿字串參數：Hermes 會照工具的 schema 改其他型別（數字、布林；陣列欄位收到一個字串包成陣列、收到 JSON 字串解開），
  兩邊看到的值不一樣；字串它不改。
  每件工作（交辦研究也是）另外記 search-mcp 的網路搜尋，給網搜轉送認是哪件；Hermes 開著工具搜尋時 MCP 工具包在
  `tool_call` 裡，照它的寫法拆開。
- 每件工作記 Claude 回應裡每個叫工具區塊的 id（`RelayJob.seen_tool_uses`，最多 `_SEEN_TOOL_USES_KEPT` 個、滿了丟最舊的）：
  區塊一出現就記（串流、整份回應都是；參數讀不懂的也記），先記再把那一塊轉給 Hermes，所以 Hermes 送回這個 id 時一定
  已經在了。只記 Hermes 自己的請求的回應，付費網搜備援的不記。
- 每件工作記最近一次沒送成的原因（`RelayJob.failure`：沒金鑰、總開關關著、額度、帳寫不進去、上游的錯、連不上，種類跟
  `generate_reply` 回的 `claude_` 開頭那套一樣）與被 Claude 擋下的類別（`RelayJob.refusal`）；之後收到一次完整的回應就照
  那次的更新。Hermes 遇到錯誤會自己收尾成一般的回答，送工作的那邊要看這兩個才知道該怎麼告訴發問者。
- 輸出上限：Hermes 每次都要 128K（沒有設定能改），轉送前夾到那件工作的 `max_output_tokens`；那件工作剩下的預算付不起
  這個上限時，再夾到付得起的量（至少 `_MIN_OUTPUT_TOKENS`，連這都付不起才 402），收尾那一輪才寫得出報告。夾小的代價是
  回答被截斷時 Hermes 會自己續寫。
- Claude 記帳：送出前照 `llm_service.claude_input_tokens` 估輸入（跟直接打 Claude 同一份：圖一張照上限算，不把 base64 當文字）、加上這次輸出上限的輸出費用（`claude_usage.estimate_usd`），照工作區預扣
  （`ClaudeLedger`），一次呼叫就不會超出預算與額度；超過任何一個上限都回 402
  `billing_error`、`x-should-retry: false`（回 429 Hermes 會一直重送）；回來後照 `message_start` 的輸入、快取與最後一個
  `message_delta` 的輸出結算。結算丟到背景：對方中途斷線時處理函式會被取消，已經收到的用量照樣記。上游回錯（4xx、5xx）
  撤銷預扣；送出了卻一點用量都沒收到（對方中途斷線、被叫停）時照輸入的估計結算：輸入可能已經算錢了，輸出還沒開始，
  不保留輸出那一半。用量帳寫不進去就拒絕、通知群主。上游回的錯照 `anthropic_client.classify_status` 分類：工作區或組織
  的上限、預付額度、月上限、金鑰這類帳號那邊的錯通知群主（`_ACCOUNT_ERRORS`）；整個組織用不了的、或乾爹工作區自己的，
  再記進 Claude 狀態（交辦研究照它停收單）。預付額度用完時另外請用量帳核對（`ClaudeLedger.anote_credit_out`）：
  帳上還沒用到這期總額就通知群主。

例外與決策：
- 等閘門最多 `proxy_max_wait_seconds`，超過回 503＋Retry-After：Hermes 自己會退避重試，在外面等比在 bot 裡排一長串好。
- 正在產圖（`imagegen_busy`）直接回 503：那是數十分鐘的獨佔，不值得排。
- 放在 bot 行程而不是另開容器：讓位（`stream_busy`）在同一行程才看得到，`llm_usage` 也在同一個檔。
- bot 之後呼叫 Hermes 時**不能拿著 GPU 閘門**：Hermes 會回頭打這裡要同一把鎖，行程內的鎖沒有等待上限，會互等到逾時。
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import math
import re
import secrets
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Collection, Iterable, Mapping, Optional

import aiohttp
from aiohttp import web

from llm.client.anthropic_client import ClaudeCallError, classify_status
from llm.client.http_client import LlmAPIError, LlmHttpClient, is_unreachable
from llm.client.tool_calls import ToolRunner
from llm.client.gpu_gate import GpuBusy, gpu_exclusive, imagegen_busy, wait_at_most
from llm.client.backend_admin import admin_for
from llm.retrievers.intel.client import remote_search_web
from llm.retrievers.web.searxng import WebRetrievalOutcome
from llm.retrievers.web.tools import (
    CLAUDE_WEB_MAX_TOKENS, CLAUDE_WEB_MODEL, CLAUDE_WEB_SYSTEM, CLAUDE_WEB_TOOL, WEB_FALLBACK_EXHAUSTED, WEB_SEARCH_TOOL,
    WebSearch, openai_web_blocks,
)
from services.claude_usage import (
    FEATURE_MODEL_TRIAL, NIGHTLY, SPONSOR, WEB_SEARCH_USD, Charge, ClaudeLedger, LedgerError, Notice, QuotaExceeded,
    Reservation, UsagePart, estimate_usd, get_ledger, is_nightly_job, openai_part_from_usage, part_from_usage,
)
from services.llm_service import (
    CLAUDE_BYTES_PER_TOKEN, LLM_SERVICE_SETTINGS, LLMService, claude_input_tokens, log_llm_usage, note_claude_outcome,
    note_openai_outcome,
)
from services.model_prices import STANDARD_INPUT_LIMIT as _STANDARD_INPUT_LIMIT
from sys_settings import sponsor_settings, switches, tool_access
from sys_settings.hermes_settings import HermesSettings
from sys_settings.llm_settings import (
    LLM_RUNTIME_CONFIG_PATH, ClaudeModelPrice, ClaudeSettings, OpenAISettings, load_llm_runtime_config,
)
from sys_settings.notify_settings import WEB_SEARCH_ARGS_HEADER, WEB_TICKET_HEADER
from sys_settings.search_settings import INTERNET_SEARCH_TOOL
from sys_settings.switches import web_fallback_provider
from sys_settings.time_settings import APP_TZ
from utils import owner_alerts
from utils.background_tasks import spawn

logger = logging.getLogger(__name__)

_BEARER = "Bearer "
_SSE_DATA = "data: "


def _anthropic_key_matches(request: web.Request, secret: str) -> bool:
    """Anthropic 格式的請求帶的金鑰對不對：anthropic 套件舊版放 `x-api-key`、新版（2.x）放 `Authorization: Bearer`，
    兩種都收（兩個都帶時看 `x-api-key`）。`secret` 是空的一律不對：沒設金鑰就不放行任何人。"""
    bearer = request.headers.get("Authorization", "")
    presented = request.headers.get("x-api-key") or (bearer[len(_BEARER):] if bearer.startswith(_BEARER) else "")
    # 用 bytes 比：str 版的 compare_digest 只收 ASCII，標頭帶非 ASCII 會變 TypeError、沒驗證的請求就打出 500
    return bool(secret) and hmac.compare_digest(presented.encode("utf-8", "surrogateescape"), secret.encode("utf-8"))


def _error(status: int, message: str, *, code: str, retry_after: int | None = None) -> web.Response:
    """OpenAI 風格的錯誤本文：客戶端照 `error.code` 與狀態碼決定要不要重試。"""
    headers = {"Retry-After": str(retry_after)} if retry_after is not None else None
    kind = "invalid_request_error" if status < 500 else "server_error"
    return web.json_response({"error": {"message": message, "type": kind, "code": code}}, status=status, headers=headers)


def _upstream_error_body(exc: LlmAPIError) -> dict[str, Any]:
    """後端回的非 2xx：本文是 JSON 就原樣交回去（客戶端看得懂 OpenAI 格式的錯），不是就包一層。"""
    try:
        parsed = json.loads(exc.detail)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        return parsed
    return {"error": {"message": exc.detail or str(exc), "type": "server_error", "code": "upstream_error"}}


class LlmProxy:
    def __init__(
        self,
        settings: HermesSettings,
        *,
        llm: LLMService | None = None,
        client: LlmHttpClient | None = None,
        gate: Callable[..., Any] = gpu_exclusive,
    ) -> None:
        self.settings = settings
        self._llm = llm or LLMService()
        self._timeout = float(LLM_SERVICE_SETTINGS.llm_timeout)
        if client is None:
            try:
                backend = load_llm_runtime_config(LLM_SERVICE_SETTINGS.llm_runtime_model_path).backend
            except RuntimeError:   # 缺檔或壞檔：當作沒有管理 API 的後端，照樣能轉送
                backend = None
            base_url = LLM_SERVICE_SETTINGS.llm_base_url
            client = LlmHttpClient(base_url=base_url, timeout=self._timeout, admin=admin_for(backend, base_url))
        self._client = client
        self._gate = gate

    def add_routes(self, app: web.Application) -> None:
        app.router.add_get("/v1/models", self.handle_models)
        app.router.add_post("/v1/chat/completions", self.handle_chat)

    def allowed_models(self) -> set[str]:
        """放行的名字：當下的主模型，加上固定代稱（有設才有）。每次現讀，換了主模型下一個請求就照新的。"""
        names = {self._llm.resolve_request_model()}
        if self.settings.proxy_model_alias:
            names.add(self.settings.proxy_model_alias)
        return names

    def backend_model(self, name: str) -> str | None:
        """對方給的模型名稱實際要送哪一顆：代稱與主模型的真名都是當下的主模型，其他名字回 None（不放行）。"""
        main = self._llm.resolve_request_model()
        return main if name and name in (main, self.settings.proxy_model_alias) else None

    def _authorized(self, request: web.Request) -> bool:
        header = request.headers.get("Authorization", "")
        if not header.startswith(_BEARER):
            return False
        # 用 bytes 比：str 版的 compare_digest 只收 ASCII，標頭帶非 ASCII 會變 TypeError、沒驗證的請求就打出 500
        token = header[len(_BEARER):].encode("utf-8", "surrogateescape")
        return hmac.compare_digest(token, self.settings.api_key.encode("utf-8"))

    async def handle_models(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return _error(401, "金鑰不符", code="unauthorized")
        data = [{"id": name, "object": "model", "owned_by": "local"} for name in sorted(self.allowed_models())]
        return web.json_response({"object": "list", "data": data})

    async def handle_chat(self, request: web.Request) -> web.StreamResponse:
        if not self._authorized(request):
            logger.warning("拒絕模型請求：金鑰不符 remote=%s", request.remote)
            return _error(401, "金鑰不符", code="unauthorized")
        try:
            # 本文上限只放大這個端點（長 context 的對話會超過 aiohttp 預設的 1 MiB），/notify 維持預設
            body = await request.clone(client_max_size=self.settings.proxy_max_body_bytes).json()
        except web.HTTPRequestEntityTooLarge:
            return _error(413, "請求本文太大", code="body_too_large")
        except Exception:  # 邊界：對外的一次請求，本文壞掉只回 400
            return _error(400, "請求本文不是 JSON", code="invalid_json")
        if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
            return _error(400, "缺少 messages", code="invalid_request")

        asked = str(body.get("model") or "")
        model = self.backend_model(asked)
        if model is None:
            return _error(400, f"模型 {asked!r} 不在白名單，只放行 {sorted(self.allowed_models())}", code="model_not_found")
        body["model"] = model   # 後端只認真名：代稱在這裡換掉

        cap = self.settings.proxy_max_tokens
        # llama.cpp 以 n_predict 優先蓋掉 max_tokens、OpenAI 的 max_completion_tokens 也等價：三個一起夾、只留 max_tokens，
        # 不然帶 n_predict:-1 就能繞過上限寫到 ctx 填滿（租約每塊都續、擋不住）
        requested = [body.pop(key, None) for key in ("max_tokens", "n_predict", "max_completion_tokens")]
        valid = [v for v in requested if isinstance(v, int) and not isinstance(v, bool) and v > 0]
        body["max_tokens"] = min(min(valid), cap) if valid else cap
        stream = bool(body.get("stream"))
        if stream:
            options = dict(body.get("stream_options") or {})
            options["include_usage"] = True
            body["stream_options"] = options

        if imagegen_busy():
            return _error(503, "正在產圖，顯示卡被占用", code="gpu_busy", retry_after=self.settings.proxy_retry_after_seconds)

        trace = f"hermes-{int(time.time() * 1000)}"
        lease_seconds = self._timeout + self.settings.proxy_lease_extra_seconds
        try:
            async with contextlib.AsyncExitStack() as stack:
                try:
                    lease = await stack.enter_async_context(
                        wait_at_most(self._gate("hermes", lease_seconds=lease_seconds), self.settings.proxy_max_wait_seconds))
                except GpuBusy:
                    logger.warning("模型請求等 GPU 閘門超過 %.0f 秒，回 503 trace=%s", self.settings.proxy_max_wait_seconds, trace)
                    return _error(503, "顯示卡忙碌，請稍後重試", code="gpu_busy",
                                  retry_after=self.settings.proxy_retry_after_seconds)
                # 等閘門的期間主模型可能換了：拿到閘門才決定送哪顆（舊名照送會讓後端把換下來的模型載回來）
                model = self._llm.gate_model(model)
                body["model"] = model
                await self._llm.ensure_model_loaded(model)
                if lease is not None:
                    lease.renew()   # 冷載入可能吃掉大半租約；載入完成是可觀測的進展
                if stream:
                    return await self._stream(request, body, model, trace, lease)
                completion = await self._client.chat_completion_raw(body, timeout=self._timeout)
                log_llm_usage(trace, model, completion)
                return web.json_response(completion)
        except LlmAPIError as exc:
            if exc.status in (401, 403):
                # 原樣透傳 401 對方會以為是自己給 bot 的金鑰錯；這是後端在拒絕 bot，換成 502 並標明
                logger.warning("模型後端拒絕驗證 HTTP %s trace=%s", exc.status, trace)
                return _error(502, f"模型後端拒絕驗證（HTTP {exc.status}）", code="upstream_auth")
            # 後端回非 2xx：狀態碼與本文原樣交回去，對方才知道是請求的問題還是後端的問題
            return web.json_response(_upstream_error_body(exc), status=exc.status or 502)
        except Exception as exc:  # 邊界：對外的一次請求，連不上、逾時在這裡轉成狀態碼
            if is_unreachable(exc):
                logger.warning("模型請求轉發失敗（後端連不上或逾時）trace=%s: %s", trace, exc)
                return _error(503, f"模型後端連不上或逾時: {exc}", code="backend_unavailable",
                              retry_after=self.settings.proxy_retry_after_seconds)
            logger.exception("模型請求轉發失敗 trace=%s", trace)
            return _error(500, f"轉發失敗: {exc}", code="proxy_error")

    async def _stream(self, request: web.Request, body: dict[str, Any], model: str, trace: str, lease: Any) -> web.StreamResponse:
        """把後端的 SSE 一行一行原樣寫給對方；進入串流前後端已回 2xx（非 2xx 在 `chat_completion_stream` 就丟出去）。

        送出 200 之後出錯只能在串流裡講：寫一個 `data: {"error": …}` 再結束。對方斷線就直接收工（閘門照放）。
        """
        async with self._client.chat_completion_stream(body, timeout=self._timeout) as upstream:
            response = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
            await response.prepare(request)
            usage_chunk: dict[str, Any] = {}
            last_blank = True   # SSE 的 event 以空行結束；錯誤塊要寫在新的 event 裡，不能黏在前一個 data 行後面
            try:
                async for line in upstream.aiter_lines():
                    await response.write((line + "\n").encode("utf-8"))
                    last_blank = line == ""
                    if lease is not None:
                        lease.renew()
                    if line.startswith(_SSE_DATA) and ('"usage"' in line or '"timings"' in line):
                        try:
                            chunk = json.loads(line[len(_SSE_DATA):])
                        except ValueError:
                            continue
                        if isinstance(chunk, dict):
                            for key in ("usage", "timings"):
                                if chunk.get(key):
                                    usage_chunk[key] = chunk[key]
            except (ConnectionResetError, ConnectionError):
                logger.info("模型請求的對方中途斷線 trace=%s", trace)
                return response
            except Exception as exc:  # 邊界：200 已經送出，只能在串流裡回報
                logger.warning("模型請求串流中斷 trace=%s: %s", trace, exc)
                with contextlib.suppress(ConnectionResetError, ConnectionError):
                    payload = {"error": {"message": str(exc), "type": "server_error", "code": "stream_failed"}}
                    prefix = "" if last_blank else "\n"
                    await response.write((prefix + _SSE_DATA + json.dumps(payload, ensure_ascii=False) + "\n\n").encode("utf-8"))
            with contextlib.suppress(ConnectionResetError, ConnectionError):
                await response.write_eof()
        log_llm_usage(trace, model, usage_chunk)
        return response


# ── 線上轉送端點：Hermes 經這裡送出 Messages 或 Responses，金鑰、記帳、預算都在 bot ──

#: 一定拿掉的欄位（見模組說明的規則）
_DROP_FIELDS = ("temperature", "top_p", "top_k", "speed", "inference_geo", "mcp_servers", "container", "fallbacks")
#: 不轉的 beta：快速模式（兩倍價）、官方換手重試（Hermes 認不得回應裡的 fallback 區塊）
_DROP_BETA_PREFIXES = ("fast-mode", "server-side-fallback")
#: 「對不上的思考區塊丟掉、不要 400」要的 beta
THINKING_BINDING_BETA = "thinking-binding-controls-2026-08-01"
#: 回給 Hermes 的上游回應標頭：Anthropic 套件照這些決定要不要重試、怎麼退避
_PASS_HEADERS = ("request-id", "retry-after", "x-should-retry", "content-type")
_PASS_HEADER_PREFIXES = ("anthropic-ratelimit-",)
#: 沒帶 anthropic-version 時用的版本
_DEFAULT_API_VERSION = "2023-06-01"
#: 預算快用完時，這次呼叫的輸出上限最少夾到多少（再少寫不出一段像樣的回答，不如直接 402 讓那件收尾）
_MIN_OUTPUT_TOKENS = 1024
#: 每件工作最多記幾個叫工具區塊的 id，滿了丟最舊的（接著同一件的請求帶著最近叫的那幾個，舊的丟了照樣認得）
_SEEN_TOOL_USES_KEPT = 2000
#: 帶圖的題目，Hermes 會在文字後面接上每張圖的提示行；只放行這個樣子的尾巴，其他多出來的字一律算對不上
_IMAGE_TAIL = re.compile(r"\s+(?:\[Image attached[^\]\n]{0,400}\]\s*){1,16}")


def _digest(text: str) -> str:
    """指紋的雜湊；落單的代理字元照樣算得出來（Discord 訊息裡可能有），登記與比對兩邊同一個算法。"""
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


@dataclass(frozen=True)
class InputMark:
    """一件工作題目的指紋：正規化後的字數與 sha256、有沒有附圖。題目原文不留在轉送端點。"""

    length: int
    #: 不進 repr：短題目的雜湊猜得回原文，工作被印進 log 時不帶出去
    digest: str = field(repr=False)
    images: bool = False

    def match(self, text: str, has_image: bool) -> Optional[str]:
        """請求第一則 user 訊息的文字（去掉頭尾空白的）是不是這個題目：一字不差回 `exact`；帶圖的題目後面只多了
        Hermes 的圖片提示行回 `tail`；其他回 None。不收「包含」：短題目會對上別人的請求，算錯人的帳。"""
        if len(text) == self.length:
            return "exact" if _digest(text) == self.digest else None
        if (self.images and has_image and len(text) > self.length
                and _digest(text[:self.length]) == self.digest and _IMAGE_TAIL.fullmatch(text[self.length:])):
            return "tail"
        return None


def input_mark(value: Any) -> Optional[InputMark]:
    """`JobSpec.input` → 指紋；讀不出文字回 None（這件不能靠內容認）。只做型別檢查、不丟例外：登記工作時在開跑前算，
    丟了那件就開不成。"""
    text, images = value, False
    if isinstance(value, list):
        last = value[-1] if value else None
        text = last.get("content") if isinstance(last, Mapping) else None
        if isinstance(text, list):
            parts = [part for part in text if isinstance(part, Mapping)]
            images = any(part.get("type") == "image_url" for part in parts)
            # Hermes 把圖片提示接在第一個文字段後面，比對時看的也是那一段
            text = next((part.get("text") for part in parts if part.get("type") == "text"), None)
    if not isinstance(text, str) or not text.strip():
        return None
    text = text.strip()     # Hermes 送出前會去掉頭尾空白，要跟它實際送的比
    return InputMark(len(text), _digest(text), images)


def _first_user_text(body: Any) -> Optional[tuple[str, bool]]:
    """請求的第一則 user 訊息 → （去掉頭尾空白的文字, 有沒有圖片區塊）；不是 user、沒有文字、本文讀不懂回 None。"""
    messages = body.get("messages") if isinstance(body, Mapping) else None
    first = messages[0] if isinstance(messages, list) and messages else None
    if not isinstance(first, Mapping) or first.get("role") != "user":
        return None
    text, image = first.get("content"), False
    if isinstance(text, list):
        blocks = [block for block in text if isinstance(block, Mapping)]
        image = any(block.get("type") == "image" for block in blocks)
        text = next((block.get("text") for block in blocks if block.get("type") == "text"), None)
    if not isinstance(text, str) or not text.strip():
        return None
    return text.strip(), image


def _history_tool_ids(body: Any) -> list[str]:
    """請求的對話裡帶的叫工具 id：assistant 訊息裡叫工具區塊的 id、user 訊息裡工具結果對應的 id。"""
    found: list[str] = []
    messages = body.get("messages") if isinstance(body, Mapping) else None
    for message in messages if isinstance(messages, list) else []:
        content = message.get("content") if isinstance(message, Mapping) else None
        role = message.get("role") if isinstance(message, Mapping) else None
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, Mapping):
                continue
            if role == "assistant" and block.get("type") == "tool_use":
                use_id = block.get("id")
            elif role == "user" and block.get("type") == "tool_result":
                use_id = block.get("tool_use_id")
            else:
                continue
            if isinstance(use_id, str) and use_id:
                found.append(use_id)
    return found


def _continues(job: "RelayJob", body: Any) -> Optional[bool]:
    """這個請求是不是接著這件工作的對話：對話裡帶的叫工具 id 有一個是 Claude 回給這件的就是（True）；帶了 id 卻沒有
    一個是這件記著的（False：多半是別的 session 送的；這件很久以前叫的、超過上限丟掉的 id 也落在這裡）；一個 id 都
    沒帶看不出來（None：第一個請求、壓縮對話的請求）。id 是 Anthropic 產生的，只有收到那則回應的 session 送得回來。"""
    ids = _history_tool_ids(body)
    if not ids:
        return None
    return any(use_id in job.seen_tool_uses for use_id in ids)


def _summary_shaped(body: Any) -> bool:
    """Hermes 壓縮對話時送的那種請求的樣子：只有一則 user 訊息、不帶工具。"""
    messages = body.get("messages") if isinstance(body, Mapping) else None
    return (isinstance(messages, list) and len(messages) == 1 and isinstance(messages[0], Mapping)
            and messages[0].get("role") == "user" and not body.get("tools"))


def _value_shape(value: str) -> str:
    """標頭的值長什麼樣（給群主看 Hermes 換了什麼算法）：前四個字、總長、後面是不是十六進位。"""
    rest = value[4:]
    hexadecimal = bool(rest) and all(char in "0123456789abcdefABCDEF" for char in rest)
    return f"{value[:4]}…（共 {len(value)} 字，後面{'是' if hexadecimal else '不是'}十六進位）"


def _text_shape(body: Any, mark: InputMark) -> str:
    """第一則訊息的樣子，不含內容：字串或區塊、文字幾個字、幾張圖，跟登記的字數與有沒有圖。"""
    messages = body.get("messages") if isinstance(body, Mapping) else None
    first = messages[0] if isinstance(messages, list) and messages else None
    content = first.get("content") if isinstance(first, Mapping) else None
    seen = _first_user_text(body)
    count = f"文字 {len(seen[0])} 字" if seen else "讀不出文字"
    if isinstance(content, list):
        images = sum(1 for block in content if isinstance(block, Mapping) and block.get("type") == "image")
        shape = f"區塊、{count}、圖 {images} 張"
    else:
        shape = f"字串、{count}" if isinstance(content, str) else count
    return f"{shape}／登記 {mark.length} 字（{'有' if mark.images else '沒有'}圖）"


@dataclass
class RelayJob:
    """一件交給 Hermes 的工作：算誰的、只放行哪顆模型、最多花多少；`spent_usd` 是到目前為止結算過的，
    `notices` 是結算時新跨過的提醒門檻（交給送工作的那邊轉告乾爹），`sources` 是這件工作用到的 付費網搜來源
    （交報告時要附上），`settling` 是還在轉送中或結算還沒寫完的請求數（交報告前等它歸零，花費才準）。"""

    charge: Charge
    model: str
    budget_usd: float
    #: 這件工作每次叫 Claude 的輸出上限（token）：轉送時夾到這個數、預扣時照這個數算輸出費用
    max_output_tokens: int
    spent_usd: float = 0.0
    notices: list[Notice] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    settling: int = 0
    #: 最近一次請求的預扣估計：收尾要提早一次請求的量（下一次多半差不多大），不然收尾那一輪會被預算擋下
    last_estimate_usd: float = 0.0
    warned_missing_thinking: bool = False
    #: Claude 回了思考區塊的那幾則回應裡叫工具的區塊 id：送回來時只有這幾則少了思考區塊才算被拿掉
    #: （自適應思考在簡單的步驟會不思考、直接叫工具，那幾則本來就沒有）
    thought_tool_uses: set[str] = field(default_factory=set)
    #: Claude 回給這件的每個叫工具區塊的 id（照記下的順序，當集合用）：Hermes 會放在下一個請求的歷史裡原樣送回，
    #: 帶著其中一個的請求就是接著這件的對話
    seen_tool_uses: dict[str, None] = field(default_factory=dict)
    #: 題目的指紋：標頭的值不認得時照它認是哪件；None＝這件不靠內容認（網搜的號碼牌、讀不出文字的題目）
    input_mark: Optional[InputMark] = None
    #: 這件的第一個請求是怎麼認到的：header＝標頭是登記的值、content＝照題目內容；None＝還沒收到請求
    recognised: Optional[str] = None
    #: 第一個請求照標頭認到時，順便用內容比的結果（內容的認法在平常的請求上對不對）；None＝沒比過（還沒收到請求、
    #: 照內容認到的、那次本文讀不懂、這件沒有指紋）
    content_agrees: Optional[bool] = None
    #: 最近一次請求沒送成的原因（`generate_reply` 同一套 `claude_` 開頭的種類, 細節）；之後有一次成功就清掉。
    #: Hermes 遇到錯誤會自己收尾成一般的回答，送工作的那邊要看這個才知道是額度用完、暫停中還是連不上
    failure: Optional[tuple[str, Optional[str]]] = None
    #: 最近一次回應被 Claude 擋下時的類別（沒有類別記 `refusal`）；之後的回應沒被擋就清掉
    refusal: Optional[str] = None
    #: 對話工作交給 bot 工具端點執行的工具（聊天搜尋、讀圖）：`tools` 是這件工作自己的那組（只搜發問者看得到的頻道），
    #: `tool_names` 是它的工具名；None＝這件工作沒有 bot 的工具（交辦研究），轉送時不讀回應裡的工具呼叫
    tools: Optional[ToolRunner] = None
    tool_names: frozenset[str] = frozenset()
    #: 工具呼叫的參數要不要記進 log（對話的查詢字可能有群友的名字，呼叫端決定）
    log_queries: bool = True
    #: Claude 回應裡叫了要認是哪件的工具（bot 工具、search-mcp 的網路搜尋）、還沒被認領也還沒帶回結果的：
    #: （工具名, 參數的鍵, 記下的時刻, 那個叫工具區塊的 id）
    tickets: list[tuple[str, str, float, str]] = field(default_factory=list)
    #: 工具端點替這件工作執行過的工具呼叫（回應紀錄用）
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    #: 對話工作在 search-mcp 查了什麼（情報搜尋、網路搜尋的查詢字；跟 bot 自己的工具紀錄同一個樣子）：/askai 照它收夜間
    #: 資料庫的候選，走 Hermes 時搜尋在 search-mcp 那邊跑，bot 這邊只看得到 Claude 回應裡叫工具的參數
    lookups: list[dict[str, str]] = field(default_factory=list)
    #: 這件工作放行哪些工具（Hermes 叫 Claude 時帶的工具名：授權表給的 ∩ 這則開著的功能）；None＝不檢查
    allowed_tools: Optional[frozenset[str]] = None
    #: 工具怎麼把關（見模組說明）：enforce＝對話工作；enforce_default＝交辦研究、夜間（Hermes 預設 profile），MCP 工具
    #: 照授權表拿掉、內建工具只放行技能與待辦；record＝只記不擋：預設 profile 的請求出現工具搜尋的橋接工具時那件改成它，
    #: 之後都照它（MCP 工具藏在橋接後面，轉送端點擋不在前面）
    tool_check: str = "enforce"
    #: 記過「照授權表會擋下」的工具（每件每個工具只記一次）
    noted_tools: set[str] = field(default_factory=set)
    #: 這件工作什麼時候會被叫停（`RelayJobs.now()` 的鐘；開 run 後才有）：工具端點跑 bot 的工具不跑過這個時刻，叫停後的
    #: 結果沒人收，讀圖還會一直佔著顯示卡
    ends_at: Optional[float] = None
    #: 保護同一件的餘額，前一輪 Responses 的結算寫完才預扣下一輪。
    response_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False, compare=False)
    #: 試答只准把這件工作自己的題目送出一次，避免 Hermes 的自動重試產生第二筆費用。
    trial_price: Optional[ClaudeModelPrice] = None
    single_request: bool = False
    request_claimed: bool = False
    authorize: Optional[Callable[[], Awaitable[bool]]] = field(default=None, repr=False)
    requires_document_tool: bool = False

    async def permitted(self) -> bool:
        """只接受登記工作時 bot 留下的檢查。無法確認時不繼續付費。"""
        if self.authorize is None:
            return True
        try:
            return await self.authorize()
        except Exception as exc:  # 邊界：上層的 Discord 或資料庫授權回呼失敗，轉送端一律停止付費。
            logger.warning("線上模型無法重查工作授權 feature=%s kind=%s", self.charge.feature, type(exc).__name__)
            return False

    def claim_once(self, history: dict[str, Any]) -> bool:
        """即使標頭認得到，也只接受一次完整原題；核對和占用之間不讓出執行權。"""
        if (self.request_claimed or (self.trial_price is not None and self.charge.feature != FEATURE_MODEL_TRIAL)
                or self.allowed_tools != frozenset()
                or self.tool_check != "enforce" or self.input_mark is None or len(history["messages"]) != 1):
            return False
        seen = _first_user_text(history)
        if not seen or seen[1] or self.input_mark.match(*seen) != "exact":
            return False
        content = history["messages"][0]["content"]
        if isinstance(content, list) and len(content) != 1:
            return False
        self.request_claimed = True
        return True

    def saw_tool_use(self, use_id: str) -> None:
        """Claude 回給這件一個叫工具的區塊：記下它的 id，超過上限丟最舊的。"""
        self.seen_tool_uses[use_id] = None
        while len(self.seen_tool_uses) > _SEEN_TOOL_USES_KEPT:
            del self.seen_tool_uses[next(iter(self.seen_tool_uses))]


#: 剛結束的工作記多久（秒）：這段期間 Hermes 還打進來（被叫停的工作收尾中）只記 log，不當成設定錯誤通知群主
_RECENT_SECONDS = 3600
#: 每件工作最多記幾個學到的標頭值（一件工作 Hermes 只會帶一兩種值，多的不記）
_LEARNED_PER_JOB = 4
#: 最多記幾個「不只一件工作用過」的標頭值，滿了丟最舊的
_SHARED_KEPT = 16


#: Hermes 開著工具搜尋（tool_search）時，MCP 工具不直接出現在工具清單，Claude 叫的是這個包裝，真正的工具在參數裡
_TOOL_CALL_WRAPPER = "tool_call"
#: Hermes 工具搜尋的橋接工具（搜、看說明、叫）：請求裡有它們＝那個 profile 還開著工具搜尋
_BRIDGE_TOOLS = frozenset({"tool_search", "tool_describe", _TOOL_CALL_WRAPPER})
#: 對話工作最多記幾筆查詢（夜間資料庫的候選只看這一題查過、問句裡原樣出現的詞，幾筆就夠）
_LOOKUPS_KEPT = 20
#: search-mcp 的情報搜尋工具名（`llm.mcp_server.search`，bot 自己的情報搜尋紀錄也叫這個）
_INTEL_SEARCH_TOOL = "search"


def _note_lookup(job: RelayJob, tool: str, arguments: Any) -> None:
    """對話工作叫 search-mcp 的情報搜尋或網路搜尋：查詢字記成跟 bot 自己的工具紀錄同一個樣子（`IntelSearchSession.calls`、
    `WebSearchTools.calls`），`ambient_knowledge.askai_looked_up` 照樣讀得懂。結果在 search-mcp 那邊，網址不附。"""
    if not isinstance(arguments, Mapping) or len(job.lookups) >= _LOOKUPS_KEPT:
        return
    query = str(arguments.get("query") or "").strip()[:200]
    if not query:
        return
    if tool == INTERNET_SEARCH_TOOL:
        job.lookups.append({"tool": WEB_SEARCH_TOOL["function"]["name"], "query": query,
                            "kind": str(arguments.get("kind") or "")})
    elif tool == _INTEL_SEARCH_TOOL:
        job.lookups.append({"tool": _INTEL_SEARCH_TOOL, "query": query})


#: Hermes 替每個有 resources 或 prompts 的 MCP 條目自動加的通用工具（`mcp__<條目>__<這幾個>`）。`tools.include` 管不到它們，
#: 條目要另外設 `resources: false`、`prompts: false` 才不加；search-mcp 有這兩類的 handler，沒設時每件對話都會帶。
#: search-mcp 與 bot 的條目都沒有要給模型讀的 resources、prompts，轉送前拿掉就好，整件拒絕會讓每一則都改由本地接手
_MCP_UTILITY_TOOLS = frozenset({"list_resources", "read_resource", "list_prompts", "get_prompt"})


def _wrapped_calls(arguments: Any) -> list[tuple[str, Any]]:
    """`tool_call` 包裝裡的工具呼叫：（工具名, 參數）。參數照 Hermes 收的兩種寫法：`{"calls": [{name, arguments}, …]}` 或
    單一個 `{name, arguments}`；arguments 可能是 JSON 字串。讀不懂的那件略過。"""
    if not isinstance(arguments, Mapping):
        return []
    calls = arguments.get("calls")
    if not isinstance(calls, list):
        calls = [arguments]
    found = []
    for call in calls:
        if not isinstance(call, Mapping):
            continue
        inner_args = call.get("arguments")
        if isinstance(inner_args, str):
            try:
                inner_args = json.loads(inner_args) if inner_args.strip() else {}
            except ValueError:
                continue
        found.append((str(call.get("name") or "").strip(), inner_args if inner_args is not None else {}))
    return found


def internet_search_key(args: Any) -> str:
    """search-mcp 網路搜尋的比對鍵：查詢字與題目類型（沒給就是 general，跟工具的預設一樣）。"""
    args = args if isinstance(args, dict) else {}
    return tool_args_key({"query": str(args.get("query") or ""), "kind": str(args.get("kind") or "general")})


def tool_args_key(args: Any, keys: Optional[Collection[str]] = None) -> str:
    """工具參數的比對鍵：只拿值是字串的參數（`keys` 給了再限在這幾個：工具宣告裡型別是字串的，`string_params`），鍵排序、
    緊湊、不轉義中文。Claude 回應裡的參數與 Hermes 轉給工具端點的參數用同一個寫法比對：Hermes 會照工具的 schema 改
    其他型別（陣列欄位收到一個字串就包成陣列），只有 schema 寫字串的它原樣轉。"""
    if not isinstance(args, dict):
        return json.dumps(args, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return json.dumps({key: value for key, value in args.items()
                       if isinstance(value, str) and (keys is None or key in keys)},
                      ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def string_params(declarations: Any) -> dict[str, frozenset[str]]:
    """工具宣告（OpenAI 格式）→ 每個工具型別是字串的參數名，給 `tool_args_key` 的 `keys`。讀不懂的宣告略過。"""
    found: dict[str, frozenset[str]] = {}
    for declaration in declarations or ():
        function = declaration.get("function") if isinstance(declaration, Mapping) else None
        if not isinstance(function, Mapping):
            continue
        parameters = function.get("parameters") if isinstance(function.get("parameters"), Mapping) else {}
        properties = parameters.get("properties") if isinstance(parameters.get("properties"), Mapping) else {}
        found[str(function.get("name") or "")] = frozenset(
            name for name, spec in properties.items() if isinstance(spec, Mapping) and spec.get("type") == "string")
    return found


@dataclass(frozen=True)
class Claimed:
    """正好一件工作記著這個工具呼叫：已經從那件的記錄拿掉一筆。`at` 是那筆記下的時刻（`RelayJobs.now()` 的鐘）：
    Hermes 等工具的時間從它叫工具前就開始算，工具端點照它算還剩多少時間。"""
    job_id: str
    job: "RelayJob"
    at: float = 0.0


@dataclass(frozen=True)
class Ambiguous:
    """不只一件工作記著一樣的呼叫：分不出是哪件，什麼都沒拿掉。"""
    job_ids: tuple[str, ...]


#: 沒有任何一件工作記著這個呼叫
NO_MATCH = None


class RelayJobs:
    """進行中的 Hermes 工作：工作編號 → `RelayJob`；另外記別名（Hermes 打轉送時標頭帶的其他值）→ 工作編號，
    與剛結束的工作的編號與別名（`recently_finished`）。

    標頭的值 bot 算不出來時，照題目內容認到工作後把那個值記給那件（學到的值，`learn`）：它不像別名那樣單獨算數，
    轉送端點另外要有佐證才用；同一個值出現在第二件工作上就改記成共用的，之後不拿它認工作。都只在記憶體。"""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._jobs: dict[str, RelayJob] = {}
        self._aliases: dict[str, str] = {}
        self._recent: dict[str, float] = {}
        self._clock = clock
        #: 學到的標頭值 → 工作編號
        self._learned: dict[str, str] = {}
        #: 剛結束的工作學到的值 → 結束時刻（跟 `_recent` 同樣記一小時）
        self._recent_learned: dict[str, float] = {}
        #: 不只一件工作用過的值（不能拿來認工作）→ 記下的時刻
        self._shared: dict[str, float] = {}
        #: 認不出是哪件而拒絕的請求數
        self.unknown_requests = 0
        #: 照標頭認到時順便用內容比過的工作數、其中內容的認法對不上的
        self.shadow_checked = 0
        self.shadow_disagreed = 0

    def register(self, job_id: str, job: RelayJob, aliases=()) -> None:
        self._jobs[job_id] = job
        for alias in aliases:
            if alias != job_id:
                self._aliases[alias] = job_id

    def unregister(self, job_id: str) -> Optional[RelayJob]:
        now = self._clock()
        self._recent = {key: at for key, at in self._recent.items() if now - at < _RECENT_SECONDS}
        for alias in [a for a, target in self._aliases.items() if target == job_id]:
            del self._aliases[alias]
            self._recent[alias] = now
        self._recent_learned = {key: at for key, at in self._recent_learned.items() if now - at < _RECENT_SECONDS}
        for value in [v for v, target in self._learned.items() if target == job_id]:
            del self._learned[value]
            self._recent_learned[value] = now
        job = self._jobs.pop(job_id, None)
        if job is not None:
            self._recent[job_id] = now
        return job

    def now(self) -> float:
        return self._clock()

    def recently_finished(self, key: str) -> bool:
        """這個編號或別名的工作是不是一小時內才結束（不是設定錯誤）。"""
        at = self._recent.get(key)
        return at is not None and self._clock() - at < _RECENT_SECONDS

    def find(self, key: str) -> Optional[tuple[str, RelayJob]]:
        """標頭帶的值 → （工作編號, 工作）：工作編號或別名都認得；回的是 bot 自己的工作編號，不是標頭的值。"""
        job_id = self._aliases.get(key, key)
        job = self._jobs.get(job_id)
        return (job_id, job) if job is not None else None

    def get(self, key: str) -> Optional[RelayJob]:
        """標頭帶的值 → 工作：工作編號或別名都認得。"""
        found = self.find(key)
        return found[1] if found is not None else None

    def all(self) -> list[tuple[str, RelayJob]]:
        """登記中的每一件：（工作編號, 工作）。"""
        return list(self._jobs.items())

    def by_input(self, text: str, has_image: bool, workspace: str, provider: str = "claude") -> list[tuple[str, RelayJob]]:
        """這個工作區裡題目跟這段文字對得上的工作（`InputMark.match`）：有一字不差的就只回那幾件，沒有才回只多了
        圖片提示行的。另一個工作區的不看：網址決定算哪個工作區的錢。"""
        found: dict[str, list[tuple[str, RelayJob]]] = {"exact": [], "tail": []}
        for job_id, job in self._jobs.items():
            if job.input_mark is None or job.charge.workspace != workspace or job.charge.provider != provider:
                continue
            how = job.input_mark.match(text, has_image)
            if how is not None:
                found[how].append((job_id, job))
        return found["exact"] or found["tail"]

    def learned(self, value: str) -> Optional[tuple[str, RelayJob]]:
        """這個標頭值學給了哪件還在跑的工作；空的值、不只一件用過的值、沒學過的回 None。"""
        job_id = self._learned.get(value) if value and value not in self._shared else None
        job = self._jobs.get(job_id) if job_id is not None else None
        return (job_id, job) if job_id is not None and job is not None else None

    def learn(self, job_id: str, value: str) -> str:
        """照內容認到 `job_id` 的請求帶著這個標頭值：記給這件，回發生了什麼。`none`＝沒帶值；`known`＝早就記給這件；
        `learned`＝新記下；`full`＝這件記滿了、不記；`shared`＝這個值別件（在跑的、一小時內結束的）也用過：Hermes 沒有每件
        給不同的值，兩邊都不再認它（留給先用的那件，後來那件不帶內容的請求會算到它頭上）。"""
        if not value:
            return "none"
        if value in self._shared:
            return "shared"
        owner = self._learned.get(value)
        if owner == job_id:
            return "known"
        if owner is not None or self.recently_learned(value):
            self._learned.pop(value, None)
            self._shared[value] = self._clock()
            while len(self._shared) > _SHARED_KEPT:
                del self._shared[next(iter(self._shared))]
            return "shared"
        if sum(1 for target in self._learned.values() if target == job_id) >= _LEARNED_PER_JOB:
            return "full"
        self._learned[value] = job_id
        return "learned"

    def recently_learned(self, value: str) -> bool:
        """這個值是不是學給一件一小時內才結束的工作（而且不是不只一件用過的值）。"""
        at = self._recent_learned.get(value)
        return at is not None and value not in self._shared and self._clock() - at < _RECENT_SECONDS

    def count(self) -> int:
        return len(self._jobs)

    def only(self) -> Optional[tuple[str, RelayJob]]:
        """正好一件工作在跑就回（工作編號, 工作）；沒有或不只一件回 None（分不出是哪件叫的）。"""
        return next(iter(self._jobs.items())) if len(self._jobs) == 1 else None

    def claim_tool_call(self, tool: str, key: str, *, max_age: float, now: Optional[float] = None):
        """工具端點收到一個呼叫（工具名、`tool_args_key` 算的鍵）：找是哪件工作的。先丟掉超過 `max_age` 秒的記錄；
        正好一件工作記著就拿掉它最舊的那筆、回 `Claimed`；不只一件回 `Ambiguous`（什麼都不拿）；沒有回 `NO_MATCH`。"""
        now = self._clock() if now is None else now
        holders = []
        for job_id, job in self._jobs.items():
            job.tickets[:] = [ticket for ticket in job.tickets if now - ticket[2] <= max_age]
            if any(ticket[0] == tool and ticket[1] == key for ticket in job.tickets):
                holders.append((job_id, job))
        if len(holders) > 1:
            return Ambiguous(tuple(job_id for job_id, _ in holders))
        if not holders:
            return NO_MATCH
        job_id, job = holders[0]
        ticket = next(ticket for ticket in job.tickets if ticket[0] == tool and ticket[1] == key)
        job.tickets.remove(ticket)
        return Claimed(job_id, job, ticket[2])


#: bot 共用的那一份
RELAY_JOBS = RelayJobs()

#: 跨供應商共用工具名稱時仍預設拒絕，只有本題綁定的 OpenAI 附件工具可以例外。
_PAID_WIRE_NAMES = tool_access.wire_names(t.name for t in tool_access.TOOLS.values() if t.category == "paid_model")
#: Hermes 那邊的工具名 → 給人看的名字（狀態面板列少了哪些工具用）
_WIRE_LABELS = {tool_access.wire_name(name): tool.label for name, tool in tool_access.TOOLS.items()}


@dataclass(frozen=True)
class ToolGap:
    """對話工作的請求少了的一個工具（Hermes 那邊的名字）：`since` 第一次看到少了、`seen` 最近一次看到還少
    （`time.time()`）。`bot_tool`：bot 自己的工具端點的（聊天搜尋、讀圖），bot 重啟後 Hermes 要幾分鐘才接回來。"""

    name: str
    label: str
    bot_tool: bool
    since: float
    seen: float


class ChatToolGaps:
    """Hermes 對話工作送來的請求少了授權給那件的工具（`RelayJob.allowed_tools` 有、請求的工具清單沒有）：每個工具各自記
    從什麼時候開始少、最近一次看到還少，給狀態面板。少了只是那題查不到，不擋請求。

    - 不帶工具的請求只在這段對話還沒叫過工具時算（全部都少）：Hermes 叫到輪數上限時，最後要它總結的那次不帶任何工具、
      看不出它接上了哪些，那次之前一定叫過工具；還沒叫過就不帶，是 Hermes 一個工具都沒接上（只授權了 bot 的工具、
      bot 剛重啟時就會這樣）。
    - 這件沒授權的工具（另一個功能的、這則關掉的）這次看不出有沒有，紀錄不動；請求帶了就解除。
    - 新少了的工具記一行 WARNING（還少著不再記），帶回來了記一行 INFO。
    """

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._gaps: dict[str, ToolGap] = {}

    def observe(self, *, allowed: frozenset[str], offered: set[str], bot_servers: tuple[str, ...] = (),
                job_id: str = "") -> None:
        now = self._clock()
        back = sorted(name for name in self._gaps if name in offered)
        for name in back:
            del self._gaps[name]
        new = []
        for name in sorted(allowed - offered):
            gap = self._gaps.get(name)
            if gap is None:
                new.append(name)
                parts = name.split("__")
                gap = ToolGap(name, _WIRE_LABELS.get(name, name), len(parts) == 3 and parts[1] in bot_servers, now, now)
            self._gaps[name] = ToolGap(gap.name, gap.label, gap.bot_tool, gap.since, now)
        if new:
            logger.warning("Claude 轉送：對話工作的請求少了授權給這件的工具 %s（bot 剛重啟時是 Hermes 還沒接回 bot 的工具端點，"
                           "幾分鐘內會好；一直少就看 Hermes 對話設定的 include 與 platform_toolsets.api_server）job=%s",
                           "、".join(new), job_id)
        if back:
            logger.info("Claude 轉送：對話工作的請求又帶了 %s job=%s", "、".join(back), job_id)

    def current(self) -> list[ToolGap]:
        """還少著的工具，最早開始少的排前面。"""
        return sorted(self._gaps.values(), key=lambda gap: (gap.since, gap.name))


#: bot 共用的那一份（轉送端點記、狀態面板讀）
CHAT_TOOL_GAPS = ChatToolGaps()


def _anthropic_error(status: int, kind: str, message: str, *, retry: Optional[bool] = None,
                     extra: Optional[dict[str, Any]] = None) -> web.Response:
    """Anthropic 格式的錯誤：Anthropic 套件照 `error.type` 與狀態碼分類，`x-should-retry` 決定要不要重試。"""
    headers = {"x-should-retry": "true" if retry else "false"} if retry is not None else None
    return web.json_response({"type": "error", "error": {"type": kind, "message": message, **(extra or {})}},
                             status=status, headers=headers)


def _quota_error(message: str) -> web.Response:
    """額度不夠：402 `billing_error`，Hermes 歸成付款問題、不重試（回 429 它會一直退避重送）。"""
    return _anthropic_error(402, "billing_error", message, retry=False, extra={"code": "terminal_quota_exhausted"})


def _tool_names(body: Mapping[str, Any]) -> list[str]:
    """請求帶的工具名（照順序；沒寫名字的是空字串）。"""
    tools = body.get("tools") if isinstance(body.get("tools"), list) else []
    return [str(tool.get("name") or "") for tool in tools if isinstance(tool, dict)]


def _remove_tools(body: dict[str, Any], names: Iterable[str]) -> None:
    """轉送前從請求拿掉這幾個工具；全拿光時連 `tool_choice` 一起拿掉（只有 tool_choice 沒有工具會 400）。"""
    off = set(names)
    tools = body.get("tools") if isinstance(body.get("tools"), list) else []
    kept = [tool for tool in tools if not (isinstance(tool, dict) and tool.get("name") in off)]
    if kept:
        body["tools"] = kept
    else:
        body.pop("tools", None)
        body.pop("tool_choice", None)


def _called_tools(messages: Any) -> bool:
    """請求的對話裡已經有叫工具或工具結果的區塊。"""
    return any(isinstance(block, Mapping) and block.get("type") in ("tool_use", "tool_result")
               for message in (messages if isinstance(messages, list) else []) if isinstance(message, Mapping)
               for block in (message.get("content") if isinstance(message.get("content"), list) else []))


def _kept_tool(tool: Any) -> bool:
    """自己的工具（沒寫 type 或 custom）照轉；伺服器端工具（網搜、抓網頁、跑程式…）拿掉。"""
    return isinstance(tool, dict) and tool.get("type") in (None, "custom")


def prepare_relay_body(body: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """轉送前一定做的刪改，回（改好的本文, 拿掉或改了什麼）。每次都做一樣的事：依情況切換會讓快取與思考區塊的綁定失效。"""
    out = dict(body)
    changed = [key for key in _DROP_FIELDS if key in out]
    for key in changed:
        out.pop(key)
    tools = out.get("tools")
    if isinstance(tools, list):
        changed += [f"tool:{tool.get('type') if isinstance(tool, dict) else '?'}" for tool in tools if not _kept_tool(tool)]
        kept = [tool for tool in tools if _kept_tool(tool)]
        if kept:
            out["tools"] = kept
        else:
            out.pop("tools")
            out.pop("tool_choice", None)
    choice = out.get("tool_choice")
    if isinstance(choice, dict) and choice.get("type") in ("any", "tool"):
        changed.append(f"tool_choice:{choice['type']}")
        auto: dict[str, Any] = {"type": "auto"}
        if "disable_parallel_tool_use" in choice:
            auto["disable_parallel_tool_use"] = choice["disable_parallel_tool_use"]
        out["tool_choice"] = auto
    thinking = out.get("thinking", {"type": "adaptive"})
    if isinstance(thinking, dict) and thinking.get("type") == "adaptive":
        out["thinking"] = {**thinking, "block_binding": {"prefix_mismatch_behavior": "drop_block"}}
    return out, changed


def relay_betas(raw: str, *, binding: bool) -> str:
    """要轉給上游的 beta 清單：拿掉快速模式與官方換手重試；補了思考區塊綁定的就加它的 beta。"""
    betas = [beta.strip() for beta in (raw or "").split(",")
             if beta.strip() and not beta.strip().startswith(_DROP_BETA_PREFIXES)]
    if binding and THINKING_BINDING_BETA not in betas:
        betas.append(THINKING_BINDING_BETA)
    return ",".join(betas)


_THINKING_BLOCKS = frozenset({"thinking", "redacted_thinking"})


def _dump_content(content: Any) -> list[str]:
    """一則訊息（或工具結果）的內容寫成幾行字：圖與文件只標一個字，不貼 base64。"""
    if isinstance(content, str):
        return [content]
    lines: list[str] = []
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, Mapping):
            continue
        kind = block.get("type")
        if kind == "text":
            lines.append(str(block.get("text") or ""))
        elif kind == "image":
            lines.append("[圖]")
        elif kind == "document":
            lines.append("[文件]")
        elif kind == "thinking":
            lines.append(f"[思考] {block.get('thinking') or ''}")
        elif kind == "redacted_thinking":
            lines.append("[思考（加密）]")
        elif kind == "tool_use":
            lines.append(f"[叫工具 {block.get('name')}] {json.dumps(block.get('input'), ensure_ascii=False)}")
        elif kind == "tool_result":
            lines.append(f"[工具結果{'（錯誤）' if block.get('is_error') else ''}]")
            lines.extend(_dump_content(block.get("content")))
        else:
            lines.append(f"[{kind}]")
    return lines


def prompt_dump(body: Mapping[str, Any], *, job_id: str) -> str:
    """送給 Claude 的請求本文寫成人讀的文字（群主實測時看 Claude 實際收到什麼）：模型、思考與強度、system 全文、
    每則訊息，工具只列名稱。只讀本文：金鑰在標頭，不會寫進來。"""
    tools = body.get("tools") if isinstance(body.get("tools"), list) else []
    names = [str(tool.get("name") or tool.get("type") or "?") for tool in tools if isinstance(tool, Mapping)]
    lines = [f"==== CLAUDE PROMPT job={job_id} time={datetime.now(APP_TZ).isoformat(timespec='seconds')} ====",
             f"model: {body.get('model')}",
             f"max_tokens: {body.get('max_tokens')}",
             f"thinking: {json.dumps(body.get('thinking'), ensure_ascii=False)}",
             f"output_config: {json.dumps(body.get('output_config'), ensure_ascii=False)}",
             f"tools: {'、'.join(names) or '（無）'}",
             "", "---- system ----", *_dump_content(body.get("system")), "", "---- messages ----"]
    for number, message in enumerate(body.get("messages") if isinstance(body.get("messages"), list) else [], 1):
        if isinstance(message, Mapping):
            lines += ["", f"[{number}] {message.get('role')}", *_dump_content(message.get("content"))]
    return "\n".join(lines) + "\n"


def _missing_thinking(messages: Any, thought: set[str]) -> bool:
    """Claude 回應時有思考區塊、送回來的那則（照叫工具的區塊 id 認）卻沒有：Hermes 把轉送端點當成第三方、把思考剝掉了
    （主機名稱那招失效）。`thought` 是這件工作裡 Claude 回了思考區塊的那幾則叫工具的區塊 id。"""
    for message in messages if isinstance(messages, list) else []:
        content = message.get("content") if isinstance(message, dict) and message.get("role") == "assistant" else None
        if not isinstance(content, list):
            continue
        blocks = [block for block in content if isinstance(block, dict)]
        # id 不是字串的不是 Claude 給的那種，不拿去比（不能雜湊的值比了會出錯）
        if (any(block.get("type") == "tool_use" and isinstance(block.get("id"), str) and block["id"] in thought
                for block in blocks)
                and not any(block.get("type") in _THINKING_BLOCKS for block in blocks)):
            return True
    return False


_COUNT_FIELDS = ("model", "input", "instructions", "reasoning", "text", "tools", "tool_choice", "parallel_tool_calls")


def _responses_history(body: Any) -> dict[str, Any]:
    """只給工作認領與工具票比對用。Hermes 可能把 instructions 放在第一則 developer 裡，跳過才看得到題目。"""
    if not isinstance(body, dict):
        raise ValueError("缺少請求本文")
    raw = body.get("input")
    if isinstance(raw, str):
        raw = [{"role": "user", "content": raw}]
    if not isinstance(raw, list) or not raw:
        raise ValueError("缺少 input")
    messages = []
    results = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("input 格式不符")
        kind = item.get("type", "message")
        role = item.get("role")
        if kind == "reasoning" and isinstance(item.get("encrypted_content"), str):
            continue
        if kind == "function_call":
            messages.append({"role": "assistant", "content": [{"type": "tool_use", "id": item.get("call_id")}]})
            continue
        if kind == "function_call_output":
            results.append({"type": "tool_result", "tool_use_id": item.get("call_id")})
            content = item.get("output")
        elif kind == "message" and role in ("user", "assistant", "system", "developer"):
            content = item.get("content")
        else:
            raise ValueError("不接受代管的工具或歷史")
        blocks = []
        if isinstance(content, str):
            blocks.append({"type": "text", "text": content})
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    raise ValueError("訊息格式不符")
                if part.get("type") in ("input_text", "output_text") and isinstance(part.get("text"), str):
                    blocks.append({"type": "text", "text": part["text"]})
                elif (part.get("type") == "input_image" and "file_id" not in part
                      and str(part.get("image_url")).startswith(("data:image/jpeg;base64,", "data:image/png;base64,"))):
                    blocks.append({"type": "image"})
                else:
                    raise ValueError("只接受文字與隨訊息附上的圖")
        else:
            raise ValueError("缺少訊息內容")
        if kind == "message" and role in ("user", "assistant"):
            messages.append({"role": role, "content": blocks})
    if results:
        messages.append({"role": "user", "content": results})
    return {"messages": messages, "tools": body.get("tools")}


def _attachment_allowed_tools(job: RelayJob, body: dict[str, Any], *, responses: bool) -> frozenset[str]:
    """Hermes 註冊的是格式聯集；兩家都只拿這份工作授權的附件格式。"""
    allowed = job.allowed_tools or frozenset()
    free = allowed - _PAID_WIRE_NAMES
    name = tool_access.DOCUMENT_TOOL_NAME
    wire = tool_access.wire_name(name)
    charge = job.charge
    if (not wire or wire not in allowed or name not in job.tool_names or job.tools is None
            or job.tool_check != "enforce" or charge.provider != ("openai" if responses else "claude")
            or charge.workspace != SPONSOR
            or not charge.user_id or charge.feature not in ("askai_premium", "sponsor_chat")):
        return free
    for declaration in job.tools.tools:
        if not isinstance(declaration, dict):
            continue
        function = declaration.get("function")
        if (declaration.get("openai_output") is responses and declaration.get("type") == "function"
                and isinstance(function, dict) and function.get("name") == name
                and isinstance(function.get("description"), str) and isinstance(function.get("parameters"), dict)):
            # 只換這一題帶來的工具，不能在要求最後總結時又補上一個。
            for i, tool in enumerate(body.get("tools", [])):
                if tool["name"] == wire:
                    spec = {"name": wire, "description": function["description"]}
                    if responses:
                        spec.update(type="function", strict=False, parameters=function["parameters"])
                    else:
                        spec["input_schema"] = function["parameters"]
                    body["tools"][i] = spec
            return free | {wire}
    return free


def _responses_body(raw: dict[str, Any]) -> dict[str, Any]:
    """只轉需要的欄位。禁止遠端歷史與額外付費工具，避免繞過授權、預扣及標準費率。"""
    if any(raw.get(key) is not None for key in ("conversation", "previous_response_id", "prompt", "background_mode")):
        raise ValueError("不接受其他對話的歷史")
    tools = raw.get("tools", [])
    if not isinstance(tools, list) or any(not isinstance(tool, dict) or tool.get("type") != "function"
                                          or not isinstance(tool.get("name"), str) for tool in tools):
        raise ValueError("只接受 Hermes 函式工具")
    if raw.get("tool_choice") not in (None, "none", "auto", "required"):
        raise ValueError("不接受指定其他工具")
    if raw.get("service_tier") not in (None, "default", "auto") or raw.get("background"):
        raise ValueError("只接受標準費率")
    reasoning = raw.get("reasoning") or {}
    if (not isinstance(reasoning, dict) or reasoning.get("mode") not in (None, "standard")
            or reasoning.get("experimental")):
        raise ValueError("不接受其他推理模式")
    body = {key: raw[key] for key in _COUNT_FIELDS if raw.get(key) is not None}
    if tools:
        # 只有 bot 自己宣告的標記有效，不轉送外部傳入的同名欄位。
        body["tools"] = [{k: v for k, v in tool.items() if k != "openai_output"} for tool in tools]
    # Hermes 只有直連官方網址才會把舊的最低推理強度改成這兩款模型接受的 low。
    if reasoning.get("effort") in ("none", "minimal"):
        body["reasoning"] = {**reasoning, "effort": "low"}
    # 斷點可以寫在工具或訊息的任一層，不能只清掉最外面的設定。
    pending = [body]
    while pending:
        obj = pending.pop()
        if isinstance(obj, dict):
            if "prompt_cache_breakpoint" in obj:
                raise ValueError("不接受另設的快取斷點")
            pending.extend(obj.values())
        elif isinstance(obj, list):
            pending.extend(obj)
    body.update(stream=raw.get("stream") is True, store=False, service_tier="default",
                prompt_cache_options={"mode": "explicit"}, include=["reasoning.encrypted_content"])
    return body


def _openai_error_kind(status: int, error: Any) -> str:
    """一般限流與付款問題的 HTTP 狀態可能相同，只有帳務類或設定錯誤才要人介入。"""
    code = (error.get("code") or error.get("type")) if isinstance(error, dict) else None
    if code in ("credit_balance_exhausted", "insufficient_quota"):
        return "credit"
    if code in ("billing_hard_limit_reached", "billing_not_active", "usage_limit_reached"):
        return "billing"
    if status in (401, 403) or code == "invalid_api_key":
        return "auth"
    if status == 402:
        return "billing"
    if status == 404 or code == "model_not_found":
        return "model_not_found"
    if status == 429 or code == "rate_limit_exceeded":
        return "rate_limit"
    return "server" if status >= 500 else "bad_request"


def openai_problem(kind: str, workspace: str) -> None:
    # 錯誤本文可能包含 API 金鑰或使用者傳的資料，不轉給 Hermes、不寫入紀錄。
    alert = kind in ("credit", "billing", "auth", "model_not_found", "usage", "no_key")
    note_openai_outcome(kind, alert=alert)
    if alert:
        owner_alerts.emit("openai_api", f"{workspace}_{kind}", f"OpenAI 的 {workspace} 工作區發生錯誤（{kind}），請檢查設定與用量。")


def openai_error_body(status: int, data: bytes) -> str:
    try:
        parsed = json.loads(data)
    except (ValueError, RecursionError):
        parsed = None
    return _openai_error_kind(status, parsed.get("error") if isinstance(parsed, dict) else None)


def _openai_rejected(job: RelayJob, status: int, data: bytes, *, job_outcome: bool = True) -> web.Response:
    kind = openai_error_body(status, data)
    openai_problem(kind, job.charge.workspace)
    response = _quota_error("OpenAI 帳務暫時無法使用") if kind in ("credit", "billing") else _error(
        status if status >= 400 else 502, f"OpenAI 無法完成請求（{kind}）", code=kind)
    if job_outcome:
        return _failed(job, "claude_unavailable", kind, response)
    if response.status == 402:
        return response
    return _anthropic_error(response.status, "api_error", "OpenAI 網搜暫時無法使用", retry=False)


class _Meter:
    """從上游回應讀用量：串流讀 `message_start` 的輸入與快取、`message_delta` 的累計輸出；非串流讀整份的 `usage`。"""

    def __init__(self, model: str, on_tool_use: Optional[Callable[[str, Any, str], None]] = None,
                 on_tool_id: Optional[Callable[[str], None]] = None) -> None:
        self.model = model
        #: 一般記帳缺少型號時沿用請求模型。試答必須有上游明確回報，不能用預設值。
        self.reported_model: Optional[str] = None
        #: 回應裡每個叫工具的區塊讀完時叫一次（工具名, 參數, 那個區塊的 id）；給了才讀
        self._on_tool_use = on_tool_use
        #: 回應裡每個叫工具的區塊一出現就叫一次（那個區塊的 id）：不等參數收完，參數讀不懂的區塊 Hermes 一樣會送回來
        self._on_tool_id = on_tool_id
        self._tool_blocks: dict[int, tuple[str, list[str], str]] = {}
        self.usage: dict[str, Any] = {}
        self.transformations = 0
        #: 回應裡網搜結果的網址（只有 付費網搜備援那條會有：Hermes 那條轉送前就拿掉了伺服器端工具）
        self.urls: list[str] = []
        #: 收到最後的用量了沒（串流的 `message_delta`、非串流的整份）；沒收到時 `usage` 只有開頭的輸入
        self.finished = False
        #: 這次回應怎麼結束的、被擋下時的類別
        self.stop_reason: Optional[str] = None
        self.refusal_category: Optional[str] = None
        #: 回應裡有沒有思考區塊、叫工具的區塊 id（認下一輪送回來的歷史有沒有被拿掉思考區塊）
        self.thought = False
        self.tool_use_ids: list[str] = []
        self._buffer = b""

    @property
    def seen(self) -> bool:
        return bool(self.usage)

    def feed_message(self, message: Mapping[str, Any]) -> None:
        if isinstance(message.get("model"), str):
            self.model = self.reported_model = message["model"]
        if isinstance(message.get("usage"), Mapping):
            self.usage.update(message["usage"])
        if isinstance(message.get("input_transformations"), list):
            self.transformations += len(message["input_transformations"])
        for block in message.get("content") if isinstance(message.get("content"), list) else []:
            self._feed_block(block)
            if (self._on_tool_use is not None and isinstance(block, Mapping) and block.get("type") == "tool_use"
                    and "id" in block):       # 串流開頭那則的區塊是空的；整份回應的才有完整的參數
                self._on_tool_use(str(block.get("name") or ""), block.get("input") or {}, str(block.get("id") or ""))
        self._feed_stop(message)

    def _feed_stop(self, data: Mapping[str, Any]) -> None:
        if isinstance(data.get("stop_reason"), str):
            self.stop_reason = data["stop_reason"]
            details = data.get("stop_details")
            category = details.get("category") if isinstance(details, Mapping) else None
            self.refusal_category = category if isinstance(category, str) else None

    def _feed_block(self, block: Any) -> None:
        if not isinstance(block, Mapping):
            return
        if block.get("type") in _THINKING_BLOCKS:
            self.thought = True
        elif block.get("type") == "tool_use" and block.get("id"):
            self.tool_use_ids.append(str(block["id"]))
            if self._on_tool_id is not None:
                self._on_tool_id(str(block["id"]))
        if block.get("type") != "web_search_tool_result":
            return
        for item in block.get("content") if isinstance(block.get("content"), list) else []:
            url = item.get("url") if isinstance(item, Mapping) and item.get("type") == "web_search_result" else None
            if isinstance(url, str) and url and url not in self.urls:
                self.urls.append(url)

    def feed_sse(self, chunk: bytes) -> bytes:
        """先讀完整事件再交給 Hermes。跨區塊的工具票及錯誤也要在轉送之前處理好。"""
        self._buffer += chunk
        frames = []
        while end := re.search(rb"\r?\n\r?\n", self._buffer):
            frame, self._buffer = self._buffer[:end.end()], self._buffer[end.end():]
            payload = b"\n".join(line[5:] for line in frame.splitlines() if line.startswith(b"data:"))
            try:
                data = json.loads(payload)
            except (ValueError, RecursionError):
                data = None
            if isinstance(data, dict):
                self._event(data)
            frames.append(self._outgoing_frame(frame))
        return b"".join(frames)

    def _outgoing_frame(self, frame: bytes) -> bytes:
        return frame

    def _event(self, data: dict[str, Any]) -> None:
        if data.get("type") == "message_start" and isinstance(data.get("message"), Mapping):
            self.feed_message(data["message"])
        elif data.get("type") == "message_delta" and isinstance(data.get("usage"), Mapping):
            self.usage.update(data["usage"])
            self.finished = True
            if isinstance(data.get("delta"), Mapping):
                self._feed_stop(data["delta"])
        elif data.get("type") == "content_block_start":
            self._feed_block(data.get("content_block"))   # 網搜結果整塊在開頭這一則裡
            self._start_tool(data)
        elif data.get("type") == "content_block_delta" and self._on_tool_use is not None:
            delta = data.get("delta") if isinstance(data.get("delta"), Mapping) else {}
            block = self._tool_blocks.get(data.get("index", -1))
            if block is not None and delta.get("type") == "input_json_delta":
                block[1].append(str(delta.get("partial_json") or ""))
        elif data.get("type") == "content_block_stop" and self._on_tool_use is not None:
            self._finish_tool(data.get("index"))

    def _start_tool(self, data: Mapping[str, Any]) -> None:
        block = data.get("content_block")
        if self._on_tool_use is not None and isinstance(block, Mapping) and block.get("type") == "tool_use":
            self._tool_blocks[data.get("index")] = (str(block.get("name") or ""), [], str(block.get("id") or ""))

    def _finish_tool(self, index: Any) -> None:
        """一個叫工具的區塊收完：參數是分好幾段來的 JSON，接起來讀（空的＝沒有參數）；讀不懂就記一行、不算。"""
        name, parts, use_id = self._tool_blocks.pop(index) if index in self._tool_blocks else ("", None, "")
        if parts is None:
            return
        text = "".join(parts)
        try:
            arguments = json.loads(text) if text else {}
        except ValueError:
            # 參數可能是群友的內容（做檔是整份文件）：只記長度
            logger.warning("Claude 轉送：工具 %s 的參數讀不懂（%d 字），不記", name, len(text))
            return
        self._on_tool_use(name, arguments, use_id)

    def parts(self):
        return [part_from_usage(self.model, self.usage)]

    def trial_complete(self, model: str) -> bool:
        if not self.finished or not all(type(self.usage.get(key)) is int and self.usage[key] > 0
                                        for key in ("input_tokens", "output_tokens")):
            return False
        if isinstance(self, _ResponsesMeter):
            # Responses 可能回報同款模型的日期版本，不能把其他系列或其他版號當成同一款。
            return (self.completed and not self.problem and not self._calls
                    and re.fullmatch(re.escape(model) + r"(?:-[0-9]{4}-[0-9]{2}-[0-9]{2})?",
                                     self.reported_model or "") is not None)
        return self.reported_model == model and self.stop_reason == "end_turn" and not self.tool_use_ids


class _ResponsesMeter(_Meter):
    """Responses 的工具票在工具輸出完成時就要能認領。最後的回應還會列一次，按 call_id 去重。"""

    def __init__(self, model: str, record: Optional[Callable[[str, Any, str], None]] = None,
                 tools: Iterable[str] = (), on_tool_id: Optional[Callable[[str], None]] = None) -> None:
        super().__init__(model, record, on_tool_id)
        self._offered = frozenset(tools)
        self._calls: set[str] = set()
        self.problem: Optional[str] = None
        self.rejected = False
        self.completed = False

    def _outgoing_frame(self, frame: bytes) -> bytes:
        if self.rejected:
            error = {"type": "error", "code": self.problem, "message": "OpenAI 無法完成請求"}
            return b"event: error\ndata: " + json.dumps(error).encode() + b"\n\n"
        return frame

    def _item(self, item: Any) -> None:
        if not isinstance(item, Mapping):
            return
        if item.get("type") == "message":
            parts = item.get("content")
            if isinstance(parts, list) and any(isinstance(p, dict) and p.get("type") == "refusal" for p in parts):
                self.stop_reason = "refusal"
            return
        if item.get("type") != "function_call":
            return
        call_id, name = item.get("call_id"), item.get("name")
        if not isinstance(call_id, str) or not call_id or call_id in self._calls:
            return
        self._calls.add(call_id)
        if not isinstance(name, str) or name not in self._offered:
            return
        if self._on_tool_id:
            self._on_tool_id(call_id)
        try:
            args = json.loads(item.get("arguments") or "{}")
        except (ValueError, TypeError, RecursionError):
            return
        if isinstance(args, dict) and self._on_tool_use:
            self._on_tool_use(name, args, call_id)

    def feed_message(self, message: Mapping[str, Any]) -> None:
        if isinstance(message.get("model"), str):
            self.reported_model = message["model"]
        self.completed = message.get("status") == "completed"
        usage = message.get("usage")
        if isinstance(usage, Mapping) and all(type(usage.get(key)) is int and usage[key] >= 0
                                              for key in ("input_tokens", "output_tokens")):
            self.usage.update(usage)
        for item in message.get("output") if isinstance(message.get("output"), list) else []:
            self._item(item)
        if message.get("error") or message.get("status") == "failed":
            self.rejected = True
            self.problem = _openai_error_kind(500, message.get("error"))
        elif message.get("status") == "incomplete":
            reason = message.get("incomplete_details") or {}
            if isinstance(reason, Mapping) and reason.get("reason") == "content_filter":
                self.stop_reason = "refusal"
            else:
                self.problem = "incomplete"
        if self.usage.get("input_tokens", 0) > _STANDARD_INPUT_LIMIT:
            self.problem = "usage"
        self.finished = True

    def _event(self, data: dict[str, Any]) -> None:
        event = data.get("type")
        if event == "response.output_item.done":
            self._item(data.get("item"))
        elif event in ("response.refusal.delta", "response.refusal.done"):
            self.stop_reason = "refusal"
        elif event in ("response.completed", "response.failed", "response.incomplete"):
            if isinstance(data.get("response"), dict):
                self.feed_message({**data["response"], "status": event.removeprefix("response.")})
        elif event == "error":
            self.rejected = True
            self.problem = _openai_error_kind(500, data.get("error") or data)
            self.finished = True

    def parts(self):
        return [openai_part_from_usage(self.model, self.usage)]


#: 上游回這幾種錯代表帳號那邊要人處理（工作區或組織的花費上限、預付額度、月上限、金鑰或權限）：通知群主
_ACCOUNT_ERRORS = frozenset({"workspace_limit", "org_limit", "credit", "spend_limit", "auth", "billing"})
#: 其中整個組織都用不了的（不分工作區）
_ORG_ERRORS = frozenset({"org_limit", "credit", "spend_limit", "billing"})


def _classify_upstream(status: int, data: bytes) -> ClaudeCallError:
    """上游回的錯誤本文（`error.message`、`error.details.error_code`）→ 分類；本文讀不懂時只照狀態碼。"""
    error: Any = {}
    try:
        parsed = json.loads(data)
        error = parsed.get("error") if isinstance(parsed, dict) else {}
    except ValueError:
        pass
    error = error if isinstance(error, dict) else {}
    details = error.get("details") if isinstance(error.get("details"), dict) else {}
    return classify_status(status, str(error.get("message") or ""), details.get("error_code"))


def note_upstream_error(status: int, data: bytes, workspace: str, *, via: str = "經轉送的請求") -> str:
    """上游回錯時：帳號那邊的錯（`_ACCOUNT_ERRORS`）通知群主，整個組織用不了的、或乾爹工作區自己的上限與金鑰，再記進
    Claude 狀態（交辦研究照它停收單：研究記在乾爹工作區，夜間工作區的金鑰壞了不該擋研究）；其他 5xx 照舊只記狀態碼；
    其他 4xx 多半是這一個請求的問題，只留 log。回錯誤的種類。`via` 寫進警報：哪一種請求沒送成（群主照它找是哪條路）。"""
    error = _classify_upstream(status, data)
    kind = error.kind
    if kind in _ACCOUNT_ERRORS:
        if kind in _ORG_ERRORS or workspace == SPONSOR:
            note_claude_outcome(kind, alert=True)
        owner_alerts.emit("claude_api", kind, f"Claude API 回錯（{kind}，HTTP {status}），{via}沒送成："
                                              f"{str(error)[:200]}")
    elif status >= 500:
        note_claude_outcome(f"relay_{status}")
    return kind


def _failed(job: Optional[RelayJob], kind: str, detail: Optional[str], response: web.Response) -> web.Response:
    """回錯之前把原因記在那件工作上（認得是哪件時）。"""
    if job is not None:
        job.failure = (kind, detail)
    return response


def _permission_denied(job: RelayJob) -> web.Response:
    return _failed(job, "claude_off", "permission",
                   _anthropic_error(403, "permission_error", "這題的模型或使用資格已變更", retry=False))


#: 狀態面板列一次模型最多等幾秒
_PROBE_SECONDS = 15

#: 標頭的值 bot 算不出來時給群主的三種提醒（`claude_relay` 底下的 key）：每個行程各發一次，重測沒有東西可測
HEADER_NOTICES = frozenset({"job_header_learned", "job_header_missing", "job_header_shared"})
#: 認不出是哪件工作時寫進 log 的原因
_UNKNOWN_REASONS = {"none": "沒有對得上的", "foreign": "對話裡的工具呼叫不是那件的"}


def _unattributed_text(why: str, same: int, provider: str) -> str:
    """認不出是哪件工作而拒絕時給群主的話（照 `_resolve` 給的原因；`same` 是題目一樣的工作數）。"""
    label = "OpenAI" if provider == "openai" else "Claude"
    if why == "none":
        return (f"Hermes 打 {label} 的請求認不出是哪件工作（標頭沒帶或值不認得，題目內容也對不上進行中的工作），"
                "已拒絕、沒有扣額度；看 Hermes 的 session_affinity_header 設定")
    if why == "ambiguous":
        return (f"Hermes 打 {label} 的請求分不出是哪件工作（標頭沒帶或值不認得，有 {same} 件進行中的工作題目一模一樣），"
                "已拒絕、沒有扣額度")
    if why == "foreign":
        return (f"Hermes 打 {label} 的請求題目對得上一件進行中的工作，但對話裡的工具呼叫不是那件叫的"
                "（多半是題目一樣的另一件還在收尾），已拒絕、沒有扣額度")
    return f"Hermes 打 {label} 沒帶認得的工作編號，已拒絕、沒有扣額度；看 Hermes 的 session_affinity_header 設定"


def _real_prices() -> Mapping[str, ClaudeModelPrice]:
    return load_llm_runtime_config(LLM_RUNTIME_CONFIG_PATH).claude.models


def _openai_prices() -> Mapping[str, ClaudeModelPrice]:
    return load_llm_runtime_config(LLM_RUNTIME_CONFIG_PATH).openai.models


class ClaudeRelay:
    def __init__(self, settings: HermesSettings, *, jobs: RelayJobs = RELAY_JOBS, ledger: Optional[ClaudeLedger] = None,
                 claude_settings: Optional[ClaudeSettings] = None,
                 prices: Callable[[], Mapping[str, ClaudeModelPrice]] = _real_prices,
                 openai_settings: Optional[OpenAISettings] = None,
                 openai_prices: Callable[[], Mapping[str, ClaudeModelPrice]] = _openai_prices,
                 owner_id: Callable[[], int] = lambda: 0, tool_gaps: Optional[ChatToolGaps] = None) -> None:
        self.settings = settings
        self.jobs = jobs
        self._ledger = ledger
        self.claude_settings = claude_settings or ClaudeSettings()
        self.openai_settings = openai_settings or OpenAISettings()
        self._openai_prices = openai_prices
        self._prices = prices
        #: 群主的 Discord id（介面層交進來；0＝沒有群主）：只有群主自己的工作會把送出的請求寫進除錯檔
        self._owner_id = owner_id
        self._tool_gaps = tool_gaps
        #: 通知過「預設 profile 還開著工具搜尋」了沒：每件夜間與交辦研究都會碰到，一個行程講一次就夠
        self._bridge_warned = False
        #: 標頭的值算不出來的那幾種提醒（`HEADER_NOTICES`）發過哪幾種：之後每個請求都一樣，一個行程各講一次就夠
        self._header_told: set[str] = set()

    @property
    def ledger(self) -> ClaudeLedger:
        return self._ledger or get_ledger()

    @property
    def tool_gaps(self) -> ChatToolGaps:
        return self._tool_gaps if self._tool_gaps is not None else CHAT_TOOL_GAPS

    def add_routes(self, app: web.Application) -> None:
        app.router.add_post("/{workspace:sponsor|nightly}/v1/messages", self.handle_messages)
        app.router.add_post("/openai/{workspace:sponsor|nightly}/v1/responses", self.handle_responses)
        app.router.add_get("/{workspace:sponsor|nightly}/v1/models", self.handle_models)

    def _authorized(self, request: web.Request) -> bool:
        return _anthropic_key_matches(request, self.settings.relay_key)

    def _workspace_key(self, workspace: str) -> str:
        return self.claude_settings.workspace_key(workspace)

    async def handle_models(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return _anthropic_error(401, "authentication_error", "金鑰不符", retry=False)
        names = sorted(self._prices())
        data = [{"type": "model", "id": name, "display_name": name} for name in names]
        return web.json_response({"data": data, "has_more": False, "first_id": names[0] if names else None,
                                  "last_id": names[-1] if names else None})

    async def handle_responses(self, request: web.Request) -> web.StreamResponse:
        return await self._handle(request, provider="openai")

    async def handle_messages(self, request: web.Request) -> web.StreamResponse:
        return await self._handle(request, provider="claude")

    async def _handle(self, request: web.Request, *, provider: str) -> web.StreamResponse:
        workspace = request.match_info["workspace"]
        if not self._authorized(request):
            logger.warning("%s 轉送：金鑰不符 remote=%s", provider, request.remote)
            return _anthropic_error(401, "authentication_error", "金鑰不符", retry=False)
        value = request.headers.get(self.settings.relay_job_header, "")
        raw, bad = await self._read_body(request)
        responses = provider == "openai"
        history = raw
        if responses and bad is None:
            try:
                history = _responses_history(raw)
            except ValueError as exc:
                history, bad = None, _error(400, str(exc), code="invalid_request")
        found, how, why, same = self._resolve(value, history, workspace, provider)
        job_id, job = found or (value, None)
        if job is not None and job.charge.provider != provider:
            return _anthropic_error(403, "permission_error", "工作不屬於這個供應商", retry=False)
        known = job if job is not None and job.charge.workspace == workspace else None
        if known is not None and known.recognised is None:
            if how == "header" and bad is None:
                self._shadow_check(job_id, known, history, workspace)
            known.recognised = how
        if responses:
            if switches.current().openai_mode != "on":
                return _failed(known, "claude_off", "openai", _error(403, "OpenAI 暫停中", code="disabled"))
            api_key = self.openai_settings.workspace_key(workspace)
        else:
            api_key = self._workspace_key(workspace)
        if not api_key:
            if responses and known is not None:
                openai_problem("no_key", workspace)
            label = "OpenAI" if responses else "Claude"
            return _failed(known, "claude_unavailable", "no_key",
                           _anthropic_error(403, "permission_error", f"{workspace} 工作區沒有設 {label} 金鑰", retry=False))
        if not responses and switches.current().claude_mode != "on":
            return _failed(known, "claude_off", None, _anthropic_error(403, "permission_error", "線上模型暫停中", retry=False))
        if job is None and why == "finished":
            logger.info("%s 轉送：工作已經結束，拒絕收尾中的請求 job=%r", provider, value[:60])
            return _anthropic_error(403, "permission_error", "這件工作已經結束", retry=False)
        if job is None or job.charge.workspace != workspace:
            self.jobs.unknown_requests += 1
            reason = f"{same} 件題目一樣" if why == "ambiguous" else _UNKNOWN_REASONS.get(why, "工作區不對")
            logger.warning("%s 轉送：認不得的工作 workspace=%s job=%r 原因=%s", provider, workspace, job_id[:60], reason)
            owner_alerts.emit("claude_relay", "unattributed", _unattributed_text(why, same, provider), severity="warning")
            return _anthropic_error(403, "permission_error", "沒有對應的工作", retry=False)
        if bad is not None:
            return _failed(job, "claude_unavailable", "bad_request", bad)
        if not isinstance(history, dict) or not isinstance(history.get("messages"), list):
            return _failed(job, "claude_unavailable", "bad_request",
                           _anthropic_error(400, "invalid_request_error", "缺少 messages", retry=False))
        if raw.get("model") != job.model:
            return _failed(job, "claude_unavailable", "bad_request", _anthropic_error(
                400, "invalid_request_error", f"這件工作只放行 {job.model}，收到 {raw.get('model')!r}", retry=False))
        if not await job.permitted():
            return _permission_denied(job)
        price = job.trial_price or (self._openai_prices if responses else self._prices)().get(job.model)
        if price is None:
            return _failed(job, "claude_unavailable", "bad_request",
                           _anthropic_error(400, "invalid_request_error", f"價目表沒有 {job.model}", retry=False))
        if (job.trial_price is not None or job.single_request) and not job.claim_once(history):
            reason = "trial_request" if job.trial_price is not None else "single_request"
            return _failed(job, "claude_unavailable", reason,
                           _anthropic_error(403, "permission_error", "這件工作只接受一次原題", retry=False))

        if responses:
            try:
                body = _responses_body(raw)
            except ValueError as exc:
                return _failed(job, "claude_unavailable", "bad_request", _error(400, str(exc), code="invalid_request"))
            # 萬一上層給了付費工具也不允許跨供應商扣款。夜間的工具授權也不能退回只記錄。
            if job.tool_check not in ("enforce", "enforce_default") or any(
                    name in _BRIDGE_TOOLS for name in _tool_names(body)):
                return _failed(job, "claude_unavailable", "chat_tools", _error(403, "無法檢查工具", code="invalid_tools"))
        else:
            body, changed = prepare_relay_body(raw)
            if changed:
                logger.info("Claude 轉送：拿掉或改了 %s job=%s", "、".join(changed), job_id)
        if responses or (job.tool_check == "enforce" and job.allowed_tools and job.allowed_tools & _PAID_WIRE_NAMES):
            job.allowed_tools = _attachment_allowed_tools(job, body, responses=responses)
        self._drop_answered(job, history)
        if job.allowed_tools is not None and job.tool_check == "enforce":
            if not self._check_chat_tools(history if responses else body, job, job_id):
                return _failed(job, "claude_unavailable", "document_tool", _anthropic_error(
                    403, "permission_error", "製檔工具尚未連線", retry=False))
            refused = self._limit_chat_tools(body, job, job_id)
            if refused is not None:
                return refused
        elif job.allowed_tools is not None and job.tool_check == "enforce_default":
            refused = self._limit_default_tools(body, job, job_id)
            if refused is not None:
                return refused
        if responses:
            async with job.response_lock:
                return await self._send_responses(request, body, api_key, job, job_id, price)
        # 不接成 elif：預設 profile 那件可能剛因為工具搜尋改成只記，這一則也要記
        if job.allowed_tools is not None and job.tool_check == "record":
            for name in _tool_names(body):
                self._note_unlisted(job, name, job_id)
        if not job.warned_missing_thinking and _missing_thinking(body.get("messages"), job.thought_tool_uses):
            job.warned_missing_thinking = True
            logger.warning("Claude 轉送：有叫工具的那則沒有思考區塊，Hermes 可能把轉送端點當成第三方了 job=%s", job_id)
            owner_alerts.emit("claude_relay", "thinking_stripped",
                              "Hermes 送來的歷史少了思考區塊（升級 Hermes 後主機名稱那招可能失效），研究會比較貴、比較慢",
                              severity="warning")

        # 跟直接打 Claude 同一份估法：圖照上限算，不把 base64 當成文字（同一題換條路，額度的結果才一樣）
        input_tokens = claude_input_tokens(body.get("system"), body.get("messages"), body.get("tools"))
        if job.trial_price is not None:
            # 試答只有一則短文字，保守地用每位元組一個 token 和最貴的快取寫入單價預扣。
            input_tokens = (input_tokens + 1) * CLAUDE_BYTES_PER_TOKEN
            price = price.model_copy(update={"input": max(price.input, price.cache_write_5m, price.cache_write_1h)})
        reservation = await self._reserve_turn(job, job_id, body, "max_tokens", price, input_tokens)
        if isinstance(reservation, web.Response):
            return reservation
        if job.trial_price is not None:
            if self.jobs.get(job_id) is not job or switches.current().claude_mode != "on":
                await asyncio.shield(spawn(self.ledger.arelease(reservation), name="撤銷已停止的 Claude 試答預扣"))
                return _failed(job, "claude_off", None, _error(403, "工作已停止", code="disabled"))
            reservation = replace(reservation, claude_trial_price={job.model: job.trial_price})

        thinking = body.get("thinking")
        binding = isinstance(thinking, dict) and "block_binding" in thinking
        headers = {"x-api-key": api_key, "content-type": "application/json",
                   "anthropic-version": request.headers.get("anthropic-version") or _DEFAULT_API_VERSION}
        betas = relay_betas(request.headers.get("anthropic-beta", ""), binding=binding)
        if betas:
            headers["anthropic-beta"] = betas
        owner = self._owner_id()
        if owner and job.charge.user_id == str(owner):
            await self._write_prompt_log(body, job_id)
        return await self._forward(request, body, headers, job, job_id, reservation, input_tokens)

    async def _send_responses(self, request: web.Request, body: dict[str, Any], api_key: str, job: RelayJob,
                              job_id: str, price: ClaudeModelPrice) -> web.StreamResponse:
        """排隊、計數、預扣期間都可能停用或換價。每次等完都重查，已經預扣的要退回。"""
        def stopped() -> Optional[web.Response]:
            if (self.jobs.get(job_id) is not job or switches.current().openai_mode != "on"
                    or (job.trial_price or self._openai_prices().get(job.model)) != price):
                return _failed(job, "claude_off", "openai", _error(403, "工作已停止", code="disabled"))
            return None

        if (refused := stopped()) is not None:
            return refused
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        count = await self._count_input(job, body, headers)
        if isinstance(count, web.Response):
            return count
        if (refused := stopped()) is not None:
            return refused
        reservation = await self._reserve_turn(job, job_id, body, "max_output_tokens", price, count)
        if isinstance(reservation, web.Response):
            return reservation
        if (refused := stopped()) is not None:
            await asyncio.shield(spawn(self.ledger.arelease(reservation), name="撤銷已停止的 OpenAI 工作預扣"))
            return refused
        # 串流可能跨過價目表更新，已送出的這一輪仍按送出當時的單價結算。
        reservation = replace(reservation, openai_price={job.model: price})
        meter = _ResponsesMeter(job.model, self._ticket_recorder(job, job_id), _tool_names(body), job.saw_tool_use)
        return await self._forward(request, body, headers, job, job_id, reservation, count,
                                   feature="hermes-openai", meter=meter)

    async def _count_input(self, job: RelayJob, body: dict[str, Any], headers: dict[str, str]) -> int | web.Response:
        """照實際給的工具、圖片、推理歷史向同一工作區算長度。算不到就停，避免猜錯後整次加價。"""
        url = self.settings.openai_upstream.rstrip("/") + "/v1/responses/input_tokens"
        payload = {key: body[key] for key in _COUNT_FIELDS if key in body}
        try:
            async with self._session() as session, session.post(url, json=payload, headers=headers,
                                                                 allow_redirects=False) as upstream:
                data = await upstream.read()
                if upstream.status != 200:
                    return _openai_rejected(job, upstream.status, data)
                reply = json.loads(data)
                count = reply.get("input_tokens") if isinstance(reply, dict) else None
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, RecursionError):
            count = None
        if type(count) is not int or count <= 0:
            openai_problem("input_tokens", job.charge.workspace)
            return _failed(job, "claude_unavailable", "input_tokens", _error(502, "無法核對輸入長度", code="input_tokens"))
        if count > _STANDARD_INPUT_LIMIT:
            return _failed(job, "claude_unavailable", "long_context",
                           _error(400, "輸入超出標準費率的長度", code="context_length_exceeded"))
        return count

    async def _reserve_turn(self, job: RelayJob, job_id: str, body: dict[str, Any], limit_name: str,
                            price: ClaudeModelPrice, input_tokens: int) -> Reservation | web.Response:
        asked = body.get(limit_name)
        if isinstance(asked, bool) or not isinstance(asked, int) or not 0 < asked <= job.max_output_tokens:
            asked = job.max_output_tokens
        left = job.budget_usd - job.spent_usd - estimate_usd(job.model, {job.model: price}, input_tokens=input_tokens, max_tokens=0)
        affordable = int(left * 1_000_000 / price.output) if price.output > 0 else asked
        if left < 0 or affordable < min(asked, _MIN_OUTPUT_TOKENS):
            return _failed(job, "claude_unavailable", "job_budget",
                           _quota_error(f"這件工作的預算 {job.budget_usd:.2f} 美元用完了"))
        body[limit_name] = min(asked, affordable)
        estimate = estimate_usd(job.model, {job.model: price}, input_tokens=input_tokens, max_tokens=body[limit_name])
        if job.single_request and not 0 < estimate <= job.budget_usd:
            return _failed(job, "claude_unavailable", "job_budget", _quota_error("本題預扣估計超出上限"))
        job.last_estimate_usd = estimate
        try:
            return await self.ledger.areserve(job.charge, estimate)
        except QuotaExceeded as exc:
            return _failed(job, "claude_quota", exc.scope,
                           _quota_error(exc.describe()))
        except LedgerError as exc:
            logger.error("線上轉送：用量帳寫不進去，拒絕 job=%s：%s", job_id, exc)
            owner_alerts.emit("claude_ledger", "relay", f"{job.charge.provider} 用量帳寫不進去，Hermes 的請求先拒絕：{exc}")
            return _failed(job, "claude_ledger", None, _quota_error("用量帳寫不進去，先不送"))

    def _resolve(self, value: str, body: Any, workspace: str, provider: str
                 ) -> tuple[Optional[tuple[str, RelayJob]], str, str, int]:
        """標頭的值 → （（工作編號, 工作）或 None, 怎麼認到的, 認不到的原因, 題目一樣的工作數）。
        登記的值（工作編號、別名）直接算數，內容不看；其他的值照第一則 user 訊息對題目的指紋，學到的值只當佐證
        （規則見模組說明）。原因：none＝對不上、ambiguous＝幾件題目一樣、foreign＝題目對得上但叫工具的 id 不是那件的；
        finished＝值是一小時內結束的工作的（登記的值不看內容；學到的值是在原本該回 none、foreign 的時候），呼叫端
        安靜地拒絕。值是這件自己學到的、題目只對得上這一件時不查 foreign。"""
        found = self.jobs.find(value)
        if found is not None:
            return found, "header", "", 0
        if self.jobs.recently_finished(value):
            # 算得出來的值、那件剛結束：是它收尾中的請求，不看內容（不改算給題目一樣的別件）
            return None, "header", "finished", 0
        seen = _first_user_text(body)
        matches = self.jobs.by_input(seen[0], seen[1], workspace, provider) if seen else []
        same = len(matches)
        learned = self.jobs.learned(value)
        gone = "finished" if self.jobs.recently_learned(value) else ""
        if not matches:
            # 題目對不上：學到的值單獨不算數，要有第二個佐證
            if (learned is not None and learned[1].charge.workspace == workspace
                    and learned[1].charge.provider == provider and self._backed(learned, body)):
                return learned, "content", "", 0
            return None, "content", gone or "none", 0
        if len(matches) > 1:
            # 題目一樣的幾件：只有對話裡帶著自己叫過的工具的那一件分得出來
            matches = [match for match in matches if _continues(match[1], body) is True]
            if len(matches) != 1:
                return None, "content", "ambiguous", same
        else:
            own_value = learned is not None and learned[0] == matches[0][0]
            if not own_value and _continues(matches[0][1], body) is False:
                # 題目對得上，但對話裡的工具呼叫沒有一個是這件叫的：別件（剛結束、題目一樣的）還在收尾
                return None, "content", gone or "foreign", same
        job_id, job = matches[0]
        self._note_content_match(job_id, job, value, self.jobs.learn(job_id, value))
        return (job_id, job), "content", "", same

    def _backed(self, learned: tuple[str, RelayJob], body: Any) -> bool:
        """學到的值加上哪個佐證才算數：對話裡有這件叫過的工具；或是壓縮對話的那種請求（一則、沒帶工具），而且這件
        已經收過叫工具的回應、登記中的其他工作（兩個工作區都算）都已經認到。Hermes 叫過工具之後才會壓縮對話：還沒
        叫過工具的工作收到一則、不帶工具的請求，是別的 session 的第一個請求。還有哪件沒認到時，分不出這個請求是不是
        它的。"""
        job_id, job = learned
        continues = _continues(job, body)
        if continues is True:
            return True
        return (continues is None and _summary_shaped(body) and bool(job.seen_tool_uses)
                and all(other.recognised is not None for name, other in self.jobs.all() if name != job_id))

    def _tell_once(self, key: str, text: str) -> None:
        """標頭算不出來的提醒：同一種一個行程只發一次。"""
        if key not in self._header_told:
            self._header_told.add(key)
            owner_alerts.emit("claude_relay", key, text, severity="warning")

    def _note_content_match(self, job_id: str, job: RelayJob, value: str, outcome: str) -> None:
        """照內容認到一件之後，照 `RelayJobs.learn` 的結果記 log、提醒群主；早就記過、記滿了的不講。認到就發：這個請求
        之後還可能被總開關、預算擋下，提醒的話只講認到了、帳記在哪件。"""
        if outcome == "learned":
            logger.warning("Claude 轉送：標頭的值不認得，照題目內容認出工作、記住這個值 job=%s 標頭=%r", job_id, value[:60])
            self._tell_once("job_header_learned",
                            f"Hermes 轉送時帶的工作標頭，bot 算不出這個值（樣子：{_value_shape(value)}）。這件已經改用"
                            "題目內容認出來，帳照樣記在這件上，不會因為標頭被擋下。多半是 Hermes 升版改了算法，之後請 AI 更新 "
                            "bot 這邊的算法就好。這個提醒 bot 每次啟動只發一次。")
        elif outcome == "shared":
            # 值變成共用之後每個請求都是這個結果：一件工作記一行（行程裡的第一次一定記）
            if job.recognised is None or "job_header_shared" not in self._header_told:
                logger.warning("Claude 轉送：標頭的值不只一件工作在用，之後都照題目內容認 job=%s 標頭=%r", job_id, value[:60])
            self._tell_once("job_header_shared",
                            f"Hermes 帶的工作標頭不同工作用了同一個值（樣子：{_value_shape(value)}），不能拿它認工作。bot 改成"
                            "每個請求都照題目內容認，帳照樣記在認到的那件上；很長的工作壓縮對話時的那種請求會認不到、被擋下。"
                            "這個提醒 bot 每次啟動只發一次。")
        elif outcome == "none":
            if job.recognised is None:
                logger.info("Claude 轉送：沒帶工作標頭，照題目內容認出工作 job=%s", job_id)
            self._tell_once("job_header_missing",
                            "Hermes 轉送時沒帶工作標頭。這件已經改用題目內容認出來，帳照樣記在這件上；很長的工作壓縮對話時的"
                            "那種請求會認不到、被擋下。看 config/hermes/managed.yaml 對應 provider 的 "
                            "session_affinity_header 還在不在，或 Hermes 新版是不是改了這個設定的名字。"
                            "這個提醒 bot 每次啟動只發一次。")

    def _shadow_check(self, job_id: str, job: RelayJob, body: Any, workspace: str) -> None:
        """一件工作的第一個請求照標頭認到時，順便用內容認一次、記下對不對：標頭的算法哪天失效要靠內容認，平常就
        看得出那條路通不通。只記不改：這個請求照標頭算。"""
        if job.input_mark is None:
            return
        seen = _first_user_text(body)
        matches = self.jobs.by_input(seen[0], seen[1], workspace, job.charge.provider) if seen else []
        job.content_agrees = [name for name, _ in matches] == [job_id]
        self.jobs.shadow_checked += 1
        if not job.content_agrees:
            self.jobs.shadow_disagreed += 1
            logger.warning("Claude 轉送：題目內容的認法跟標頭不一致 job=%s 內容認成=%s 第一則=%s",
                           job_id, [name for name, _ in matches] or "沒有", _text_shape(body, job.input_mark))

    async def _read_body(self, request: web.Request) -> tuple[Any, Optional[web.Response]]:
        """請求本文解成 JSON：回（本文, None）；太大或不是 JSON 回（None, 該回的錯誤），由呼叫端決定什麼時候回、
        記在哪件工作上。"""
        try:
            return json.loads(await request.clone(client_max_size=self.settings.proxy_max_body_bytes).read()), None
        except web.HTTPRequestEntityTooLarge:
            return None, _anthropic_error(413, "request_too_large", "請求本文太大", retry=False)
        except (ValueError, RecursionError):
            # 巢狀太深的本文解到一半丟的是 RecursionError：一樣是讀不懂的本文，不能變成伺服器錯誤
            return None, _anthropic_error(400, "invalid_request_error", "請求本文不是 JSON", retry=False)

    async def _write_prompt_log(self, body: Mapping[str, Any], job_id: str) -> None:
        """群主自己的工作：這次送給 Claude 的請求覆寫進除錯檔（只留最新一份）。別人的工作不寫：乾爹串的內容不進 bot 的紀錄。"""
        path = Path(self.settings.relay_prompt_log_path)
        try:
            await asyncio.to_thread(lambda: path.write_text(prompt_dump(body, job_id=job_id), encoding="utf-8"))
        except Exception as exc:  # 邊界：除錯用的紀錄，寫壞了不能擋轉送
            logger.warning("Claude 轉送：寫不進送出的請求紀錄 job=%s：%s", job_id, exc)

    def _mcp_utility(self, name: str) -> bool:
        """Hermes 替 search-mcp 或 bot 的條目自動加的 resources、prompts 通用工具（別的條目的不算：那個條目本來就不該在）。"""
        parts = name.split("__")
        return (len(parts) == 3 and parts[0] == "mcp" and parts[2] in _MCP_UTILITY_TOOLS
                and (parts[1] == self.settings.search_mcp_server or parts[1] in self.settings.tools_mcp_servers))

    def _note_unlisted(self, job: RelayJob, name: str, job_id: str) -> None:
        """只記不擋的那件（`record`）：`mcp__` 開頭、授權表不放行的工具記一行 log（每件每個工具一次），不擋（見模組說明）。"""
        if (not name.startswith("mcp__") or name in job.allowed_tools or self._mcp_utility(name)
                or name in job.noted_tools):
            return
        job.noted_tools.add(name)
        logger.warning("Claude 轉送：照授權表會擋下的工具 %s（%s，Hermes 的工具搜尋還開著，只記、不擋）job=%s",
                       name, job.charge.feature, job_id)

    def _limit_default_tools(self, body: dict[str, Any], job: RelayJob, job_id: str) -> Optional[web.Response]:
        """交辦研究、夜間（Hermes 預設 profile）的工具，三種情況見模組說明：請求裡有工具搜尋的橋接工具 → 這件改成只記
        （回 None，呼叫端接著照只記那條記）；技能、待辦以外的內建工具 → 整件拒絕；這件不放行的 MCP 工具 → 轉送前拿掉。"""
        names = _tool_names(body)
        if any(name in _BRIDGE_TOOLS for name in names):
            job.tool_check = "record"
            logger.warning("Claude 轉送：預設 profile 還開著 Hermes 的工具搜尋，這件的工具只記、不擋 job=%s", job_id)
            if not self._bridge_warned:
                self._bridge_warned = True
                owner_alerts.emit("claude_relay", "default_tool_search",
                                  "交辦研究與夜間的工具還藏在 Hermes 的工具搜尋後面，轉送端點擋不在前面，先只記不擋；"
                                  "把 data/hermes/config.yaml 的 tools.tool_search.enabled 設成 \"off\" 再重啟 hermes",
                                  severity="warning")
            return None
        if self._bridge_warned:
            # 群主關掉工具搜尋、重啟 hermes 之後：警報解除，再打開會再通知一次
            self._bridge_warned = False
            owner_alerts.resolve("claude_relay", "default_tool_search")
        builtin = [name for name in names
                   if not name.startswith("mcp__") and name not in self.settings.default_builtin_tools]
        if builtin:
            logger.warning("Claude 轉送：預設 profile 的工作帶了不該有的 Hermes 內建工具 %s，拒絕 job=%s", builtin, job_id)
            owner_alerts.emit("claude_relay", "default_tools",
                              f"交辦研究或夜間帶了不該有的 Hermes 內建工具（{'、'.join(builtin[:5])}），已拒絕；"
                              "看 data/hermes/config.yaml 的 platform_toolsets.api_server")
            return _failed(job, "claude_unavailable", "default_tools",
                           _anthropic_error(403, "permission_error", "這件工作只放行指定的工具", retry=False))
        owner_alerts.resolve("claude_relay", "default_tools")
        # 授權表的名字都是工具表上的，Hermes 自動加的通用工具、別的條目的工具不會在裡面，一起拿掉
        off = [name for name in names if name.startswith("mcp__") and name not in job.allowed_tools]
        if off:
            _remove_tools(body, off)
            logger.info("Claude 轉送：拿掉這件不給的工具（授權表沒給、Hermes 自動加的通用工具）%s job=%s",
                        "、".join(off), job_id)
        return None

    def _check_chat_tools(self, body: Mapping[str, Any], job: RelayJob, job_id: str) -> bool:
        """必要工具離線時在預扣前停下。規劃只看 Hermes 有沒有帶工具，不修改給模型的授權。"""
        offered = set(_tool_names(body)) - {""}
        expected = job.allowed_tools or frozenset()
        required = None
        if job.requires_document_tool:
            name = tool_access.DOCUMENT_TOOL_NAME
            wire = tool_access.wire_name(name)
            if not wire:
                return False
            if any(call.get("tool") == name for call in job.tool_calls):
                # 已經交給工具的工作允許無工具收尾，避免重開一張單。
                expected = expected - {wire}
            else:
                required = wire
                expected = expected | {wire}
        if required or offered or not _called_tools(body.get("messages")):
            self.tool_gaps.observe(allowed=expected, offered=offered,
                                   bot_servers=tuple(self.settings.tools_mcp_servers), job_id=job_id)
        if not required:
            return True
        return required in offered and (tool_access.DOCUMENT_TOOL_NAME not in job.tool_names
                                        or required in (job.allowed_tools or ()))

    def _limit_chat_tools(self, body: dict[str, Any], job: RelayJob, job_id: str) -> Optional[web.Response]:
        """對話工作的工具：工具表以外的就整個拒絕、通知群主（profile 設錯時，記憶、技能這類工具會把一位發問者的資料帶進
        另一位的工作）；工具表上有、這件不放行的（授權表沒給、這則訊息關掉的，`job.allowed_tools` 沒有的）、Hermes 自動加的
        通用工具（`_mcp_utility`）轉送前拿掉。"""
        names = _tool_names(body)
        known = tool_access.all_wire_names()
        extra = [name for name in names if name not in known and not self._mcp_utility(name)]
        if extra:
            logger.warning("Claude 轉送：對話工作帶了工具表以外的工具 %s，拒絕 job=%s", extra, job_id)
            owner_alerts.emit("claude_relay", "chat_tools",
                              f"對話工作帶了不該有的工具（{'、'.join(extra[:5])}），已拒絕；看 Hermes 對話 profile 的工具設定")
            return _failed(job, "claude_unavailable", "chat_tools",
                           _anthropic_error(403, "permission_error", "對話工作只放行指定的工具", retry=False))
        off = [name for name in names if name not in job.allowed_tools]
        if off:
            _remove_tools(body, off)
            logger.info("Claude 轉送：拿掉這則不給的工具（授權表沒給、關掉的功能、Hermes 自動加的通用工具）%s job=%s",
                        "、".join(off), job_id)
        return None

    def _ticket_recorder(self, job: RelayJob, job_id: str) -> Callable[[str, Any, str], None]:
        """回應裡叫工具的區塊記成一筆，之後照它認是哪件工作叫的：每件工作都記 search-mcp 的網路搜尋（SearXNG 壞掉時
        它打網搜轉送，要記在那件的帳上）；有 bot 工具的（對話）再記叫 bot 工具的（`mcp__<bot 的條目>__<這件的工具>`，
        工具端點收到呼叫時認領）。讀回應時先記、再把那一塊轉給 Hermes，所以 Hermes 叫工具的時候這筆一定已經在了。
        只記不擋的那件（`record`：預設 profile 還開著工具搜尋）叫了授權表不放行的工具也在這裡記 log（`_note_unlisted`）。"""
        def record(name: str, arguments: Any, use_id: str) -> None:
            if name == _TOOL_CALL_WRAPPER:
                for inner, inner_args in _wrapped_calls(arguments):
                    record(inner, inner_args, use_id)
                return
            parts = name.split("__")
            if len(parts) != 3 or parts[0] != "mcp":
                return
            if job.allowed_tools is not None and job.tool_check == "record":
                self._note_unlisted(job, name, job_id)
            if parts[1] == self.settings.search_mcp_server and job.allowed_tools is not None and job.tool_check == "enforce":
                _note_lookup(job, parts[2], arguments)
            if parts[1] == self.settings.search_mcp_server and parts[2] == INTERNET_SEARCH_TOOL:
                key = internet_search_key(arguments)
            elif job.tools is not None and parts[1] in self.settings.tools_mcp_servers and parts[2] in job.tool_names:
                key = tool_args_key(arguments, string_params(getattr(job.tools, "tools", None)).get(parts[2]))
            else:
                return
            now = self.jobs.now()
            job.tickets[:] = [t for t in job.tickets if now - t[2] <= self.settings.tools_ticket_seconds]
            job.tickets.append((parts[2], key, now, use_id))
        return record

    @staticmethod
    def _drop_answered(job: RelayJob, body: Mapping[str, Any]) -> None:
        """這次請求最後一則帶回的工具結果：對應的那幾筆記錄丟掉（呼叫已經做完；SearXNG 正常時網路搜尋的那筆不會被
        認領，不丟的話之後一樣的查詢會分不出是哪件）。"""
        messages = body.get("messages") if isinstance(body.get("messages"), list) else []
        last = messages[-1] if messages and isinstance(messages[-1], Mapping) else {}
        content = last.get("content") if isinstance(last.get("content"), list) else []
        answered = {str(block.get("tool_use_id") or "") for block in content
                    if isinstance(block, Mapping) and block.get("type") == "tool_result"}
        if answered and job.tickets:
            job.tickets[:] = [t for t in job.tickets if t[3] not in answered]

    def _session(self) -> aiohttp.ClientSession:
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=self.settings.relay_read_timeout_seconds)
        return aiohttp.ClientSession(timeout=timeout)

    async def _list_models(self, session: aiohttp.ClientSession, provider: str, key: str, *,
                           refresh_workspace: Optional[str] = None) -> tuple[set[str], str]:
        """授權被拒時只停該工作區。其他錯誤不更新，避免清單第二頁逾時讓使用者選不到模型。"""
        responses = provider == "openai"
        url = (self.settings.openai_upstream if responses else self.settings.relay_upstream).rstrip("/") + "/v1/models"
        headers = ({"Authorization": f"Bearer {key}"} if responses
                   else {"x-api-key": key, "anthropic-version": _DEFAULT_API_VERSION})
        active: set[str] = set()
        params: dict[str, str] = {}
        cursors = set()
        today = datetime.now(APP_TZ).date().isoformat()
        for _ in range(30):
            async with session.get(url, headers=headers, params=params, allow_redirects=False,
                                   timeout=aiohttp.ClientTimeout(total=_PROBE_SECONDS)) as upstream:
                status, data = upstream.status, await upstream.read()
            if status != 200:
                if status in (401, 403) and refresh_workspace is not None:
                    sponsor_settings.update_catalog(provider, refresh_workspace, set())
                kind = openai_error_body(status, data) if responses else _classify_upstream(status, data).kind
                return set(), f"不通（{kind}，HTTP {status}）"
            page = json.loads(data)
            if not isinstance(page, dict) or not isinstance(page.get("data"), list):
                raise ValueError("沒有模型清單")
            rows = page["data"]
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"].strip():
                    raise ValueError("模型欄位不是預期的格式")
                # Anthropic 的 retires_at 是預告，是否已停用看 lifecycle。OpenAI 回的是停用日。
                if responses:
                    cutoff = row.get("shutdown_date")
                    if cutoff and str(cutoff)[:10] <= today:
                        continue
                elif row.get("lifecycle") not in (None, "active"):
                    continue
                active.add(row["id"])
            more = page.get("has_more", False)
            if not isinstance(more, bool):
                raise ValueError("分頁欄位不是預期的格式")
            if not more:
                return active, ""
            cursor = page.get("last_id") or (rows[-1]["id"] if rows else None)
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                break
            cursors.add(cursor)
            params = {"after" if responses else "after_id": cursor}
        raise ValueError("模型清單沒有讀完")

    async def probe_keys(self, provider: str = "claude", *, refresh: bool = False,
                         pending: Optional[list[str]] = None) -> tuple[bool, str]:
        """重測和每日同步沿用同一條連線。只列模型，不送對話，不觸發生成。"""
        if provider not in ("claude", "openai"):
            raise ValueError("不認得的線上模型供應商")
        settings = self.openai_settings if provider == "openai" else self.claude_settings
        notes, ok = [], True
        async with self._session() as session:
            for workspace in (SPONSOR, NIGHTLY):
                key = settings.workspace_key(workspace)
                if not key:
                    notes.append(f"{workspace} 沒設")
                    continue
                try:
                    active, problem = await self._list_models(session, provider, key,
                                                              refresh_workspace=workspace if refresh else None)
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, RecursionError) as exc:
                    problem = f"連不上或清單不完整（{type(exc).__name__}）"
                if problem:
                    ok = False
                    notes.append(f"{workspace} {problem}")
                    continue
                notes.append(f"{workspace} 通")
                if refresh:
                    newer = sponsor_settings.update_catalog(provider, workspace, active)
                    if newer:
                        notes.append(f"{workspace} 新版待核價與驗收 {'、'.join(sorted(newer))}")
                        if pending is not None:
                            pending.extend(newer)
        return ok, "；".join(notes)

    @staticmethod
    def _passed_headers(upstream: aiohttp.ClientResponse) -> dict[str, str]:
        return {name: value for name, value in upstream.headers.items()
                if name.lower() in _PASS_HEADERS or name.lower().startswith(_PASS_HEADER_PREFIXES)}

    async def _forward(self, request: web.Request, body: dict[str, Any], headers: dict[str, str], job: RelayJob,
                       job_id: str, reservation: Reservation, input_tokens: int, *, meter: Optional[_Meter] = None,
                       feature: str = "hermes-claude", unfinished: Optional[list[UsagePart]] = None,
                       job_outcome: bool = True) -> web.StreamResponse:
        """送到上游、回應原樣交回，用量記在 `job`。`meter` 給了就用它讀用量（呼叫端之後要看回應內容時），
        沒給照 `job.model` 新建；`feature` 是 `llm_usage` 那行的功能名；`unfinished`：串流中途斷掉、沒收到最後的用量時
        改照這份結算（不給就照已經收到的那部分）。上游回錯時照錯誤種類判斷要不要通知群主（`note_upstream_error`）。
        `job_outcome`：這次的結果（沒送成的原因、被擋下）記不記在那件工作上；付費網搜備援不記，它失敗不代表主模型失敗。"""
        job.settling += 1      # 轉送中也算：工作結束時要等它送完、結算寫完，花費才準
        # 呼叫端給的讀法不接 `saw_tool_use`：備援使用自己的回應，工具編號不算進主模型
        meter = meter or _Meter(job.model, self._ticket_recorder(job, job_id), on_tool_id=job.saw_tool_use)
        outcome = "release"   # 送出前撤銷，送出後依實際用量或保留的預估值結算。
        responses = isinstance(meter, _ResponsesMeter)
        url = (self.settings.openai_upstream.rstrip("/") + "/v1/responses" if responses
               else self.settings.relay_upstream.rstrip("/") + "/v1/messages")
        accepted = False
        try:
            # 排隊或預扣時可能已失去加成。檢查途中取消也應撤銷，不能按已送出估列。
            if not await job.permitted():
                return _permission_denied(job)
            outcome = "keep"
            async with self._session() as session, session.post(url, json=body, headers=headers,
                                                                 allow_redirects=False) as upstream:
                passed = self._passed_headers(upstream)
                if upstream.status >= 300:
                    outcome = "release"
                    data = await upstream.read()
                    if responses:
                        return _openai_rejected(job, upstream.status, data, job_outcome=job_outcome)
                    logger.warning("Claude 轉送：上游回 %s job=%s：%s", upstream.status, job_id, data[:300])
                    kind = note_upstream_error(upstream.status, data, job.charge.workspace)
                    if kind == "credit":
                        await self.ledger.anote_credit_out()
                    if job_outcome:
                        job.failure = ("claude_unavailable", kind)
                    return web.Response(status=upstream.status, body=data, headers=passed)
                accepted = True
                if not responses:
                    note_claude_outcome()
                if not body.get("stream"):
                    data = await upstream.read()
                    try:
                        message = json.loads(data)
                        if isinstance(message, dict):
                            meter.feed_message(message)
                            meter.finished = True
                    except (ValueError, RecursionError):
                        pass
                    outcome = "settle" if meter.seen else "keep"
                    if isinstance(meter, _WebResponsesMeter):
                        return meter.reply()
                    if isinstance(meter, _ResponsesMeter) and (meter.problem or not meter.seen):
                        return _error(502, "OpenAI 未完整回應", code=meter.problem or "usage")
                    return web.Response(status=upstream.status, body=data, headers=passed)
                response = web.StreamResponse(status=upstream.status, headers=passed)
                await response.prepare(request)
                async for chunk in upstream.content.iter_any():
                    outgoing = meter.feed_sse(chunk)
                    if meter.seen:
                        outcome = "settle"
                    if outgoing:
                        await response.write(outgoing)
                await response.write_eof()
                return response
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            if responses:
                if not accepted:
                    outcome = "release"
                    openai_problem("connection", job.charge.workspace)
                    if job_outcome:
                        job.failure = ("claude_unavailable", "connection")
                if isinstance(meter, _WebResponsesMeter):
                    return _anthropic_error(502, "api_error", "OpenAI 網搜連線中斷", retry=False)
                return _error(502, "OpenAI 連線中斷", code="connection")
            if meter.seen:
                logger.warning("Claude 轉送：串流中斷，照已經收到的用量記帳 job=%s：%s", job_id, exc)
                return web.Response(status=502)
            outcome = "release"
            note_claude_outcome("relay_connection")
            if job_outcome:
                job.failure = ("claude_unavailable", "connection")
            logger.warning("Claude 轉送：連不上上游 job=%s：%s", job_id, exc)
            return _anthropic_error(502, "api_error", f"連不上 Claude：{type(exc).__name__}", retry=True)
        finally:
            if meter.thought:
                job.thought_tool_uses.update(meter.tool_use_ids)
            if isinstance(meter, _ResponsesMeter) and accepted:
                # 只有完整回應才算成功。串流錯誤也會包在 HTTP 200 裡。
                problem = meter.problem or (None if meter.seen and meter.finished else "usage")
                if problem:
                    openai_problem(problem, job.charge.workspace)
                    if job_outcome:
                        job.failure = ("claude_unavailable", problem)
                    job_outcome = False
                else:
                    note_openai_outcome()
                if meter.rejected and not meter.seen:
                    outcome = "release"
            if job_outcome and meter.finished:
                job.failure = None
                job.refusal = (meter.refusal_category or "refusal") if meter.stop_reason == "refusal" else None
            if job.trial_price is not None and not (accepted and meter.trial_complete(job.model)):
                job.failure = job.failure or ("claude_unavailable", "trial_response")

            # 呼叫端斷線時也要記帳。Responses 的用量只在最後一則，中途斷掉時照預扣算。
            if outcome == "release":
                work = self._release(job, reservation)
            else:
                if outcome == "settle" and unfinished is not None and not meter.finished:
                    logger.warning("Claude 轉送：串流中途斷掉、沒收到最後的用量，照保守的估計結算 job=%s", job_id)
                    parts = unfinished
                elif meter.seen:
                    parts = meter.parts()
                else:
                    output = body["max_output_tokens"] if responses else 0
                    logger.warning("%s 轉送：沒收到用量，照估計結算 job=%s", job.charge.provider, job_id)
                    parts = unfinished or [UsagePart(meter.model, input_tokens=input_tokens, output_tokens=output)]
                work = self._settle(job, job_id, reservation, parts, meter.transformations, feature=feature)
            task = spawn(work, name="線上模型轉送結算")
            if responses:
                await asyncio.shield(task)

    async def _release(self, job: RelayJob, reservation: Reservation) -> None:
        try:
            await self.ledger.arelease(reservation)
        finally:
            job.settling -= 1

    async def _settle(self, job: RelayJob, job_id: str, reservation: Reservation, parts: list[UsagePart],
                      transformations: int = 0, *, feature: str = "hermes-claude") -> None:
        try:
            try:
                settled = await self.ledger.asettle(reservation, parts)
            except LedgerError as exc:
                if job.trial_price is not None:
                    job.failure = ("claude_ledger", "trial_settlement")
                if reservation.charge.provider == "openai":
                    # 這筆仍在帳上預扣中，下一輪不能再花一次。
                    job.spent_usd += reservation.estimate_usd
                logger.error("線上轉送：結算寫不進去 job=%s：%s", job_id, exc)
                owner_alerts.emit("claude_ledger", "relay", f"{job.charge.provider} 用量帳結算寫不進去（Hermes 那件工作的花費沒記到）：{exc}")
                return
            job.spent_usd += settled.cost_usd
            job.notices.extend(settled.notices)
            logger.info("llm_usage feature=%s job=%s model=%s usd=%.4f transformations=%d",
                        feature, job_id, parts[-1].model if parts else job.model, settled.cost_usd, transformations)
        finally:
            job.settling -= 1      # 花費與門檻記好了才算寫完


# ── 付費網搜備援的轉送端點 ──

#: bot 自己的網搜請 search-mcp 查時登記的號碼牌 → SearXNG 壞掉改用付費網搜時算誰的（`remote_web_search`）
WEB_TICKETS = RelayJobs()
#: 預扣時另外加上的輸入估計（token）：搜到的網頁會整段算成輸入，只看請求本文會估太少
_WEB_RESULT_TOKENS = 20_000
#: 網搜轉送收的請求本文上限（位元組）：裡面只有一句查詢字
_WEB_MAX_BODY_BYTES = 64 * 1024
#: 查詢字最多幾個字
_WEB_QUERY_CHARS = 500


def web_query(body: Any) -> Optional[str]:
    """網搜轉送收到的請求裡的查詢字。只收付費網搜備援的樣子：指定的模型、只帶一個網搜工具、只有一則 user 文字；
    其他都回 None。"""
    if not isinstance(body, dict) or body.get("model") != CLAUDE_WEB_MODEL:
        return None
    tools = body.get("tools")
    if not (isinstance(tools, list) and len(tools) == 1 and isinstance(tools[0], dict)
            and str(tools[0].get("type") or "").startswith("web_search_")):
        return None
    messages = body.get("messages")
    if not (isinstance(messages, list) and len(messages) == 1 and isinstance(messages[0], dict)
            and messages[0].get("role") == "user"):
        return None
    content = messages[0].get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list) and content and all(isinstance(b, dict) and b.get("type") == "text" for b in content):
        text = "".join(str(b.get("text") or "") for b in content)
    else:
        return None
    text = text.strip()
    return text if 0 < len(text) <= _WEB_QUERY_CHARS else None


def web_search_body(query: str, *, stream: bool, model: str = CLAUDE_WEB_MODEL) -> dict[str, Any]:
    """網搜轉送實際送出的請求：模型、工具、system、輸出上限、思考都照這裡的，對方給的只取查詢字與要不要串流。"""
    body: dict[str, Any] = {
        "model": model, "max_tokens": CLAUDE_WEB_MAX_TOKENS,
        "system": [{"type": "text", "text": CLAUDE_WEB_SYSTEM}],
        "messages": [{"role": "user", "content": [{"type": "text", "text": query}]}],
        "tools": [dict(CLAUDE_WEB_TOOL)], "thinking": {"type": "adaptive"}, "output_config": {"effort": "low"},
    }
    if stream:
        body["stream"] = True
    return body


def _openai_web_body(model: str, query: str) -> dict[str, Any]:
    """只把查詢字交給搜尋模型。外部請求不能指定工具、額度或代管的對話。"""
    return {
        "model": model, "instructions": CLAUDE_WEB_SYSTEM, "input": query,
        "tools": [{"type": "web_search", "search_context_size": "low",
                   "user_location": CLAUDE_WEB_TOOL["user_location"]}],
        "tool_choice": "required", "max_tool_calls": 1, "include": ["web_search_call.action.sources"],
        "max_output_tokens": CLAUDE_WEB_MAX_TOKENS, "reasoning": {"effort": "low"},
        "store": False, "stream": False, "service_tier": "default", "prompt_cache_options": {"mode": "explicit"},
    }


class _WebResponsesMeter(_ResponsesMeter):
    """上游整份讀完再回覆 search-mcp，沿用它的 Messages 格式，只交付來源和摘要。"""

    def __init__(self, model: str, *, stream: bool) -> None:
        super().__init__(model)
        self.stream = stream
        self.blocks: list[dict[str, Any]] = []
        self.searches = 0

    def _item(self, item: Any) -> None:
        super()._item(item)
        if isinstance(item, Mapping) and item.get("type") == "web_search_call":
            self.searches += 1

    def feed_message(self, message: Mapping[str, Any]) -> None:
        super().feed_message(message)
        if message.get("status") == "completed" and not self.problem and self.stop_reason != "refusal":
            self.blocks = openai_web_blocks(message)
            for block in self.blocks:
                self._feed_block(block)

    def parts(self):
        return [replace(super().parts()[0], web_searches=self.searches)]

    def reply(self) -> web.Response:
        if not self.seen or not self.blocks:
            return _anthropic_error(502, "api_error", "OpenAI 網搜沒有完整結果", retry=False)
        usage = {key: self.usage[key] for key in ("input_tokens", "output_tokens")}
        message = {"id": "msg_" + secrets.token_hex(12), "type": "message", "role": "assistant",
                   "model": self.model, "content": self.blocks, "usage": usage,
                   "stop_reason": "end_turn", "stop_sequence": None}
        if not self.stream:
            return web.json_response(message)
        events = []

        def emit(event: str, **data: Any) -> None:
            payload = json.dumps({"type": event, **data}, ensure_ascii=False)
            events.append(f"event: {event}\ndata: {payload}\n\n")

        emit("message_start", message={**message, "content": [], "stop_reason": None})
        for index, block in enumerate(self.blocks):
            emit("content_block_start", index=index, content_block=block)
            emit("content_block_stop", index=index)
        emit("message_delta", delta={"stop_reason": "end_turn", "stop_sequence": None}, usage=usage)
        emit("message_stop")
        return web.Response(body="".join(events).encode(), content_type="text/event-stream")


class WebSearchRelay(ClaudeRelay):
    """付費網搜備援的轉送端點 `/websearch/v1/messages`（Anthropic 格式）：search-mcp 用 anthropic 套件打這裡，
    bot 檢查開關與每天次數、換上工作區的金鑰、重新組請求、預扣與結算（送出與結算沿用 `ClaudeRelay`）。

    - 只認 search-mcp 專用的 `NOTIFY_SEARCH_RELAY_KEY`（建構時交進來的 `secret`；新版 anthropic 套件放在
      `Authorization: Bearer`、舊版放 `x-api-key`，兩種都收）；通知的共用密鑰、Hermes 的轉送金鑰、`X-Notify-Secret`
      標頭在這裡無效。
    - 開關：`claude_web_fallback_mode` 是 off 回 403；record 只記一行查詢字、回 403（總開關關著也照記，接線對不對
      看得到）；on 時先用 Claude，關掉 Claude 並開啟 OpenAI 才換家。
    - 每天的次數分兩份、都從用量帳讀（還在預扣中的每筆先算一次，同時打進來的不會一起超過）：夜間工作
      （`claude_usage.is_nightly_job`：夜間工作區裡那件 Hermes 工作叫的）一份，其他全部（插話、/askai、乾爹串、
      交辦研究、認不出是哪件的）共用另一份；上限照今天的額度（`BudgetToday.web_night_limit`、`web_day_limit`，錢多時
      放寬）。用完回 402，訊息是給模型轉告的 `WEB_FALLBACK_EXHAUSTED`；用到最後一次時通知群主。串流中途斷掉、沒收到
      最後的用量時照估計的輸入加一次搜尋結算（搜尋多半已經做了）。
    - 算誰的：請求帶號碼牌（`WEB_TICKET_HEADER`，bot 自己的網搜登記的，`remote_web_search`）就記那張牌；沒帶時
      （Hermes 叫的）照 search-mcp 帶的原始參數（`WEB_SEARCH_ARGS_HEADER`）認領轉送端點從那件的線上回應記下的那筆
      （同一次搜尋重送時認同一件）；那件的預算用完就 402；花費、新跨過的門檻、搜到的網址算進那件（交報告時附上來源），
      帳記在那件的 ref 底下（對話是那一串或那一題）。
      不只一件記著一樣的就拒絕；帶了參數卻認不到（本機直接用 search-mcp 的）只有 Claude 沿用夜間工作區，OpenAI 拒絕。號碼牌不對（偽造、已經收回）
      回 403，不扣任何人的額度。"""

    def __init__(self, settings: HermesSettings, secret: str, *, tickets: RelayJobs = WEB_TICKETS,
                 jobs: RelayJobs = RELAY_JOBS, ledger: Optional[ClaudeLedger] = None,
                 claude_settings: Optional[ClaudeSettings] = None,
                 prices: Callable[[], Mapping[str, ClaudeModelPrice]] = _real_prices,
                 openai_settings: Optional[OpenAISettings] = None,
                 openai_prices: Callable[[], Mapping[str, ClaudeModelPrice]] = _openai_prices) -> None:
        super().__init__(settings, jobs=jobs, ledger=ledger, claude_settings=claude_settings, prices=prices,
                         openai_settings=openai_settings, openai_prices=openai_prices)
        self.secret = secret
        self.tickets = tickets
        #: 最近認領過的搜尋（參數的鍵 → （工作編號, 時刻））：search-mcp 的套件遇到上游忙或逾時會帶同一組參數重送，
        #: 那時記錄已被第一次認領拿掉，工作結束後重送也不能轉扣夜間額度。
        self._claimed: dict[str, tuple[str, float]] = {}

    def add_routes(self, app: web.Application) -> None:
        app.router.add_post("/websearch/v1/messages", self.handle_messages)

    def _authorized(self, request: web.Request) -> bool:
        """比的是 search-mcp 專用的轉送金鑰，不是 Hermes 的轉送金鑰。"""
        return _anthropic_key_matches(request, self.secret)

    def _payer(self, request: web.Request) -> tuple[str, RelayJob, Charge] | web.Response:
        """這次算誰的：回（記帳用的名字, 花費算進哪件, 預扣的 Charge），不能記帳時回錯誤回應。"""
        ticket = request.headers.get(WEB_TICKET_HEADER, "")
        if ticket:
            job = self.tickets.get(ticket)
            if job is None:
                logger.warning("付費網搜轉送：號碼牌不對或已經收回 remote=%s", request.remote)
                return _anthropic_error(403, "permission_error", "號碼牌不對或已經收回", retry=False)
            return f"web-{job.charge.ref or job.charge.feature}", job, job.charge
        found = self._search_caller(request)
        if isinstance(found, web.Response):
            return found
        if found is not None:
            job_id, job = found
            if job.trial_price is not None:
                return _anthropic_error(403, "permission_error", "試答不提供網搜", retry=False)
            if job.spent_usd >= job.budget_usd:
                logger.info("付費網搜轉送：工作 %s 的預算用完了，不查", job_id)
                return _quota_error(f"這件工作的預算 {job.budget_usd:.2f} 美元用完了")
            # 記在那件工作自己的 ref 底下：對話工作的 ref 是那一串（或那一題），編號是 chat-<uuid>，記成編號的話
            # 過往對話照串讀花費時會漏掉這筆；交辦研究的 ref 就是工作編號
            return job_id, job, Charge(job.charge.workspace, "web_fallback", user_id=job.charge.user_id,
                                       ref=job.charge.ref or job_id, provider=job.charge.provider)
        charge = Charge(NIGHTLY, "web_fallback", ref="hermes")
        return "web-hermes", RelayJob(charge, CLAUDE_WEB_MODEL, math.inf, CLAUDE_WEB_MAX_TOKENS), charge

    def _search_caller(self, request: web.Request) -> tuple[str, RelayJob] | web.Response | None:
        """沒有號碼牌時是哪件 Hermes 工作叫的：照 search-mcp 帶的原始參數認領轉送端點從線上回應記下的那筆（同一次
        搜尋重送時認最近認領過的那件）；不只一件記著就拒絕；帶了參數卻認不到就不是哪件工作叫的，回 None 記夜間。
        沒帶參數（舊版的 search-mcp）時：正好一件在跑就是那件，不只一件就拒絕，一件都沒有回 None。"""
        raw = request.headers.get(WEB_SEARCH_ARGS_HEADER, "")
        if raw:
            try:
                args = json.loads(raw)
            except ValueError:
                args = None
            key = internet_search_key(args)
            now = self.jobs.now()
            claimed = self.jobs.claim_tool_call(INTERNET_SEARCH_TOOL, key, max_age=self.settings.tools_ticket_seconds,
                                                now=now)
            self._claimed = {k: v for k, v in self._claimed.items() if now - v[1] <= self.settings.tools_ticket_seconds}
            if isinstance(claimed, Claimed):
                self._claimed[key] = (claimed.job_id, now)
                return claimed.job_id, claimed.job
            if isinstance(claimed, Ambiguous):
                logger.warning("付費網搜轉送：幾件工作都叫了一樣的搜尋，分不出是哪件 jobs=%s", claimed.job_ids)
                return _anthropic_error(403, "permission_error", "分不出是哪件工作叫的搜尋", retry=False)
            earlier = self._claimed.get(key)
            if earlier:
                job = self.jobs.get(earlier[0])
                if job is not None:
                    return earlier[0], job          # 同一次搜尋的重送
                return _anthropic_error(403, "permission_error", "這件工作已結束", retry=False)
            # 帶了參數卻認不到：不是哪件 Hermes 工作的線上回應叫的（本機 Claude Code 這類直接用 search-mcp 的），
            # 記夜間；不能因為正好一件在跑就記到那位乾爹頭上
            if any(job.charge.provider != "claude" for _, job in self.jobs.all()):
                return _anthropic_error(403, "permission_error", "分不出是哪個供應商叫的搜尋", retry=False)
            return None
        found = self.jobs.only()
        if found is not None:
            return found
        if self.jobs.count():
            logger.warning("付費網搜轉送：有幾件工作在跑、認不出是哪件叫的，不查")
            return _anthropic_error(403, "permission_error", "分不出是哪件工作叫的搜尋", retry=False)
        return None

    async def handle_messages(self, request: web.Request) -> web.StreamResponse:
        if not self._authorized(request):
            logger.warning("付費網搜轉送：金鑰不符 remote=%s", request.remote)
            return _anthropic_error(401, "authentication_error", "金鑰不符", retry=False)
        current = switches.current()
        if current.claude_web_fallback_mode == "off":
            return _anthropic_error(403, "permission_error", "付費網搜備援沒開", retry=False)
        try:
            body = json.loads(await request.clone(client_max_size=_WEB_MAX_BODY_BYTES).read())
        except web.HTTPRequestEntityTooLarge:
            return _anthropic_error(413, "request_too_large", "請求本文太大", retry=False)
        except ValueError:
            return _anthropic_error(400, "invalid_request_error", "請求本文不是 JSON", retry=False)
        query = web_query(body)
        if query is None:
            return _anthropic_error(400, "invalid_request_error",
                                    "這裡只收付費網搜備援：指定的模型、一個網搜工具、一句查詢字", retry=False)
        if current.claude_web_fallback_mode == "record":
            logger.info("付費網搜備援（只記錄、沒有搜）query=%r", query[:80])
            return _anthropic_error(403, "permission_error", "付費網搜備援只記錄、沒有搜", retry=False)
        provider = web_fallback_provider(current)
        if not provider:
            return _anthropic_error(403, "permission_error", "線上模型暫停中", retry=False)
        payer = self._payer(request)
        if isinstance(payer, web.Response):
            return payer
        job_id, job, charge = payer
        if job.charge.provider != provider or charge.provider != provider:
            return _anthropic_error(403, "permission_error", "這件工作的供應商與網搜備援不同", retry=False)
        if provider == "openai" and not (request.headers.get(WEB_TICKET_HEADER) or request.headers.get(WEB_SEARCH_ARGS_HEADER)):
            return _anthropic_error(403, "permission_error", "沒有網搜號碼牌或呼叫紀錄", retry=False)
        async with job.response_lock:
            return await self._send_search(request, query, body.get("stream") is True, job_id, job, charge)

    async def _send_search(self, request: web.Request, query: str, stream: bool, job_id: str,
                           job: RelayJob, charge: Charge) -> web.StreamResponse:
        provider = charge.provider
        responses = provider == "openai"
        label = "OpenAI" if responses else "Claude"
        settings = self.openai_settings if responses else self.claude_settings
        api_key = settings.workspace_key(charge.workspace)
        if not api_key:
            return _anthropic_error(403, "permission_error", f"{charge.workspace} 工作區沒有設 {label} 金鑰", retry=False)
        prices = self._openai_prices if responses else self._prices
        rates = prices()
        model = sponsor_settings.search_model(provider, charge.workspace, rates)
        if not model or model not in rates:
            return _anthropic_error(400, "invalid_request_error", f"{label} 沒有可用且已核價的網搜模型", retry=False)
        price = rates[model]
        night = is_nightly_job(charge)
        try:
            today = await self.ledger.abudget_today(provider=provider)
            counts = await self.ledger.aweb_searches_today(provider=provider)
        except LedgerError as exc:
            logger.warning("付費網搜轉送：讀不到今天用了幾次，不查：%s", exc)
            return _anthropic_error(503, "api_error", "讀不到今天的網搜次數", retry=False)
        used, limit = (counts.night, today.web_night_limit) if night else (counts.day, today.web_day_limit)
        if used >= limit:
            return _anthropic_error(402, "billing_error", WEB_FALLBACK_EXHAUSTED, retry=False)

        meter: _Meter
        if responses:
            out = _openai_web_body(model, query)
            headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
            meter = _WebResponsesMeter(model, stream=stream)
            input_tokens = len(json.dumps(out, ensure_ascii=False).encode()) + _WEB_RESULT_TOKENS
        else:
            out = web_search_body(query, stream=stream, model=model)
            headers = {"x-api-key": api_key, "content-type": "application/json",
                       "anthropic-version": request.headers.get("anthropic-version") or _DEFAULT_API_VERSION}
            meter = _Meter(model)
            input_tokens = claude_input_tokens(out["system"], out["messages"], out["tools"]) + _WEB_RESULT_TOKENS
        estimate = estimate_usd(model, rates, input_tokens=input_tokens, max_tokens=CLAUDE_WEB_MAX_TOKENS) + WEB_SEARCH_USD
        if job.spent_usd + estimate > job.budget_usd:
            return _quota_error("這件工作的剩餘預算不夠再搜尋一次")
        try:
            reservation = await self.ledger.areserve(charge, estimate)
        except QuotaExceeded as exc:
            if exc.scope in ("web_day", "web_night"):
                return _anthropic_error(402, "billing_error", WEB_FALLBACK_EXHAUSTED, retry=False)
            return _quota_error(exc.describe())
        except LedgerError as exc:
            logger.error("付費網搜轉送：用量帳寫不進去，拒絕：%s", exc)
            owner_alerts.emit(f"{provider}_ledger", "web_search", f"{label} 用量帳寫不進去，網搜備援先拒絕：{exc}")
            return _quota_error("用量帳寫不進去，先不送")

        # 排隊及預扣期間可能已關閉、換價或取消。收回的號碼牌不再有權扣款。
        ticket = request.headers.get(WEB_TICKET_HEADER)
        active = self.tickets.get(ticket) is job if ticket else job_id == "web-hermes" or self.jobs.get(job_id) is job
        current = switches.current()
        latest = prices()
        if (not active or current.claude_web_fallback_mode != "on" or web_fallback_provider(current) != provider
                or latest.get(model) != price
                or sponsor_settings.search_model(provider, charge.workspace, latest) != model):
            await asyncio.shield(spawn(self.ledger.arelease(reservation), name="撤銷已停止的網搜預扣"))
            return _anthropic_error(403, "permission_error", "搜尋已停止或設定已變更", retry=False)
        if reservation.web_used_before is not None and reservation.web_limit is not None:
            used, limit = reservation.web_used_before, reservation.web_limit
        if responses:
            reservation = replace(reservation, openai_price={model: price})
        # 上游已經收下但沒有完整用量，按預扣用量和一次搜尋結算。
        unfinished = [UsagePart(model, input_tokens=input_tokens, web_searches=1,
                                output_tokens=CLAUDE_WEB_MAX_TOKENS if responses else 0)]
        response = await self._forward(request, out, headers, job, job_id, reservation, input_tokens, meter=meter,
                                       feature="web_fallback", unfinished=unfinished, job_outcome=False)
        if meter.seen:
            searches = meter.parts()[0].web_searches
            job.sources.extend(url for url in meter.urls if url not in job.sources)
            share = "夜間工作" if night else "白天"
            if searches and used + searches >= limit:
                owner_alerts.emit(f"{provider}_web_fallback", "nightly" if night else "daily",
                                  f"今天{share}第 {used + searches} 次 {label} 網搜備援（今天{share}最多 {limit} 次），"
                                  f"之後今天{share}都不再用；SearXNG 可能壞了")
            logger.info("%s 網搜備援 job=%s 網頁=%d 今天%s第 %d 次（上限 %d）", label, job_id, len(meter.urls), share,
                        used + searches, limit)
        return response


def remote_web_search(charge: Optional[Charge] = None, *,
                      search: Optional[Callable[..., Awaitable[WebRetrievalOutcome]]] = None) -> WebSearch:
    """bot 自己的網搜（插話、/askai、乾爹串本地接手）「去查」那一步（給 `WebSearchTools(search=)`、/askai 關鍵字模式）：
    請 search-mcp 查，SearXNG 壞掉時的 付費網搜備援也在那一趟、花費記在 `charge`。每次查詢登記一張號碼牌
    （`WEB_TICKETS`），整趟有效：送出前登記、經 MCP 交給 search-mcp，它要備援時放進轉送請求的標頭、轉送端點照牌記帳；
    回來就收回（出錯、被取消也收）。沒給 `charge`、或開關 `claude_web_fallback_mode` 是 off：不登記、不帶號碼牌，
    search-mcp 就不備援；record 照樣帶，轉送端點記一行，接線對不對在開之前就看得到。備援的經過記進這次的呼叫紀錄。
    `search` 給測試換掉 MCP 那一段。"""
    async def run(query: str, kind: str, route: dict[str, Optional[str]],
                  record: Optional[dict[str, Any]] = None) -> WebRetrievalOutcome:
        ticket = ""
        current = switches.current()
        if charge is not None and current.claude_web_fallback_mode != "off":
            provider = web_fallback_provider(current)
            payer = charge
            # 插話與一般 /askai 沒有線上主模型，登記時才決定供應商。乾爹已選定模型，不能改帳。
            if provider and charge.workspace == NIGHTLY and charge.ref in ("ambient", "askai"):
                payer = replace(charge, provider=provider)
            if current.claude_web_fallback_mode == "record" or payer.provider == provider:
                ticket = secrets.token_urlsafe(24)
                WEB_TICKETS.register(ticket, RelayJob(payer, CLAUDE_WEB_MODEL, math.inf, CLAUDE_WEB_MAX_TOKENS))
        try:
            return await (search or remote_search_web)(query, kind=kind, ticket=ticket, record=record, **route)
        finally:
            if ticket:
                WEB_TICKETS.unregister(ticket)
    return run
