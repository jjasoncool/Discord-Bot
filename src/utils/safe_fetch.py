"""抓外人寫的網址：群友貼的圖與連結預覽、PTT 內文的連結、巴哈與 FB 與官網文章裡的圖、活動封面、連結轉貼的預檢。
網址出自別人寫的內容，所以不讓 aiohttp 自己跟轉址、每一跳都重新檢查、只連公開網路上的位址、邊讀邊算大小。

架構定位：基礎層（`utils`），只依賴 aiohttp（含它帶的 yarl）與標準庫，選用 fake_useragent（瀏覽器的識別字串，沒裝就用
  內建的幾個）；不 import discord。上層：讀圖（`llm.preprocess.vision_image`、`llm.retrievers.images.document_images`）、
  轉發（`services.relay` 的各監看）、活動排程（`services.events.event_scheduler`）、連結轉貼（`utils.link_fix`）、
  夜間資料庫查證網頁佐證（`llm.ambient.ambient_knowledge`）。

介面：
- `read_capped(resp, max_bytes, truncate=False)`：讀取固定端點的回應也可共用長度限制，過大回 None。
- `public_only_session()`：給這裡用的連線。主機名稱解析到內部網路的位址就不連；不自動解壓；不記 cookie；不看代理伺服器的
  環境變數；不帶識別字串（User-Agent）。要帶就每次請求自己給 `headers`。
- `fetch(session, url, *, allowed=public_url, max_bytes, timeout, connect_timeout=, read_timeout=, max_redirects=, headers=,
  truncate=False)` → `Fetched`：抓一次。每一跳先問 `allowed(網址)`；轉址自己跟、最多 `max_redirects` 次；邊讀邊算，超過
  `max_bytes` 就停（`truncate=True` 時改成留前 `max_bytes` 個位元組、其餘不讀，給只看網頁開頭標籤的）；所有轉址加起來
  不超過 `timeout` 秒，`read_timeout` 是兩段資料之間最多等幾秒（大檔給長的總時限時，卡住的連線不用等到總時限）。
- `browser_headers(accept=IMAGE_ACCEPT)`：像瀏覽器的請求標頭（識別字串每次從桌機瀏覽器裡隨機挑一個）；抓網頁給 `accept=PAGE_ACCEPT`。
  轉發抓圖、PTT 讀網頁開頭、活動封面、查證網頁都用這一份。
- `public_url(url)`：一般外人網址的檢查：只收 http、https，不帶帳號密碼，只走預設埠，主機寫成 IP 時要是公開位址
  （IPv6 裡包著 IPv4 的，裡面那個也要是公開的）。
- `Fetched`：`data` 有值就是抓到了；抓不到時 `reason` 給 log，`kind` 是 `gone`（對方說沒有或不給）、`retry`（暫時的）、
  `refused`（不去：名單外、轉址太多、內部位址、網址格式不對）、`too_big`（超過上限）。另有 `status`、`content_type`、
  `final_url`。網路、網址的問題都用 `kind` 回報，不往外丟例外：呼叫端多半是一次轉發一整篇，一張圖不該拖垮整篇。
- `InternalAddressError`、`public_addresses(found, host)`：解析結果只留公開位址；`is_public_ip(ip)`：一個位址算不算公開的。

規則：
- 外人寫的網址一律走 `fetch` 加 `public_only_session`。守衛（`test_shared_conventions`）擋這幾個資料夾自己開連線、
  讓 aiohttp 自己跟轉址。連內部服務（爬蟲的 API、通知伺服器）的不算，那些主機是程式自己組的。
- 主機寫成 IP 字面值時連線不經 DNS，`public_only_session` 的檢查擋不到，所以 `public_url` 另外看。看的是 aiohttp
  真正會連的主機（yarl 正規化之後）：全形數字、圈號數字、用「。」隔開的 IP 都會被正規化成一般的 IP，照原字串判斷會當成
  主機名稱放行、然後直接連過去。
"""
from __future__ import annotations

import functools
import ipaddress
import random
import socket
import time
from dataclasses import dataclass
from typing import Callable, Mapping, Optional
from urllib.parse import urljoin

REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
#: 4xx 裡算暫時的：逾時、太早、請求太多；其餘 4xx 是對方說沒有或不給
RETRY_4XX = frozenset({408, 425, 429})
_DEFAULT_PORTS = {"http": 80, "https": 443}
#: IPv6 裡包著 IPv4 的寫法：NAT64 的固定前綴（後 32 位是 IPv4）
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
#: 下載時限看的時鐘（測試換成假的）
_monotonic = time.monotonic
#: 抓圖、抓網頁時給的 Accept
IMAGE_ACCEPT = "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"
PAGE_ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
#: fake_useragent 沒裝或讀不到它的資料時挑的識別字串（都是桌機的）：有的站對不帶、或帶程式庫名字的請求回 403
_BROWSER_AGENTS = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:128.0) Gecko/20100101 Firefox/128.0",
)


@dataclass(frozen=True)
class Fetched:
    data: Optional[bytes]
    reason: str = ""
    kind: str = ""
    status: Optional[int] = None
    content_type: str = ""
    final_url: str = ""


class InternalAddressError(OSError):
    """主機名稱解析出來的位址都不在公開網路上。"""


def is_public_ip(ip) -> bool:
    """公開網路上的位址。IPv6 裡包著 IPv4 的（`::ffff:a.b.c.d`、6to4、NAT64），裡面那個也要是公開的。"""
    if ip.version == 6:
        embedded = ip.ipv4_mapped or ip.sixtofour or (
            ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF) if ip in _NAT64 else None)
        if embedded is not None and not embedded.is_global:
            return False
    return ip.is_global


def public_addresses(found: list, host: str) -> list:
    """DNS 解析結果只留公開網路的位址；一個都不剩就丟 `InternalAddressError`（不連過去）。"""
    public = []
    for item in found:
        try:
            if is_public_ip(ipaddress.ip_address(item["host"])):
                public.append(item)
        except ValueError:      # 帶網卡代號的 IPv6 這類位址：當成不是公開的
            continue
    if not public:
        raise InternalAddressError(f"{host} 解析出來的位址都不在公開網路上")
    return public


@functools.lru_cache(maxsize=1)
def _user_agents():
    """fake_useragent 的產生器，只建一次（每次建都會重讀它的資料檔，在 event loop 上同步跑）。只挑桌機的：手機版的網頁常轉到
    另一個網址、內容也不同，讀網頁工具與夜間核對網頁佐證各在自己的行程挑，平台不同就拿到不同的頁面。沒裝、讀不到資料回 None。"""
    try:
        from fake_useragent import UserAgent  # type: ignore
        return UserAgent(platforms=["desktop"])
    except Exception:  # 邊界：選用套件，沒裝、資料檔讀不到、版本不合都改用內建的幾個
        return None


def _browser_agent() -> str:
    agents = _user_agents()
    if agents is not None:
        try:
            return str(agents.random)
        except Exception:  # 邊界：選用套件挑不出來時改用內建的幾個
            pass
    return random.choice(_BROWSER_AGENTS)


def browser_headers(*, accept: str = IMAGE_ACCEPT) -> dict[str, str]:
    """像瀏覽器的請求標頭：轉發抓圖、讀網頁、查證網頁佐證用（`public_only_session` 本身不帶識別字串）。每次叫都重挑一個
    識別字串：同一個站連著抓時不會每次都同一個。"""
    return {"User-Agent": _browser_agent(), "Accept": accept, "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
            "Cache-Control": "no-cache", "Pragma": "no-cache"}


def public_url(url: str) -> bool:
    from yarl import URL

    try:
        parsed = URL(url)
        host = parsed.raw_host or ""        # aiohttp 連的就是這個（正規化過、IDNA 編碼過）
        port = parsed.explicit_port
    except (ValueError, TypeError, IndexError):     # IndexError：主機那段有方括號又以 @ 結尾（`https://[]@/x`）時解析器丟的
        return False
    if parsed.scheme not in _DEFAULT_PORTS or not host or parsed.raw_user or parsed.raw_password:
        return False
    if port is not None and port != _DEFAULT_PORTS[parsed.scheme]:
        return False
    try:
        return is_public_ip(ipaddress.ip_address(host))
    except ValueError:
        return True             # 主機名稱：解析的時候由 `public_only_session` 擋內部位址


def public_only_session():
    """不連內部網路的連線。不自動解壓：開著的話對方送 gzip 壓過的回應，一小段網路資料就能在記憶體裡解出幾十 MB，
    邊讀邊算的大小上限擋不到這一步。不帶識別字串：aiohttp 預設的 `Python/… aiohttp/…` 會被有的圖床照程式庫的名字擋
    （imgur 回 429）。"""
    import aiohttp
    from aiohttp.abc import AbstractResolver

    class PublicOnlyResolver(AbstractResolver):
        def __init__(self) -> None:
            self._inner = aiohttp.DefaultResolver()

        async def resolve(self, host, port=0, family=socket.AF_INET):
            return public_addresses(await self._inner.resolve(host, port, family), host)

        async def close(self) -> None:
            await self._inner.close()

    return aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=PublicOnlyResolver()), auto_decompress=False,
                                 cookie_jar=aiohttp.DummyCookieJar(), trust_env=False,
                                 headers={"Accept-Encoding": "identity"}, skip_auto_headers=("User-Agent",))


async def fetch(session, url: str, *, allowed: Callable[[str], bool] = public_url, max_bytes: int, timeout: float,
                connect_timeout: float = 5.0, read_timeout: Optional[float] = None, max_redirects: int = 3,
                headers: Optional[Mapping[str, str]] = None, truncate: bool = False) -> Fetched:
    import aiohttp

    current = url
    deadline = _monotonic() + timeout
    for _ in range(max_redirects + 1):
        try:
            permitted = allowed(current)
        except ValueError:
            permitted = False
        if not permitted:
            return Fetched(None, "網址不在允許的範圍", "refused", final_url=current)
        left = deadline - _monotonic()
        if left <= 0:
            return Fetched(None, "下載超過時限", "retry", final_url=current)
        try:
            async with session.get(current, allow_redirects=False, headers=dict(headers or {}),
                                   timeout=aiohttp.ClientTimeout(total=left, sock_connect=min(connect_timeout, left),
                                                                 sock_read=read_timeout)) as resp:
                content_type = (resp.headers.get("Content-Type") or "").lower()
                if resp.status in REDIRECT_STATUSES:
                    location = resp.headers.get("Location")
                    if not location:
                        return Fetched(None, f"HTTP {resp.status} 沒有轉址目標", "refused", resp.status, final_url=current)
                    current = urljoin(current, location)     # 目標壞掉丟的 ValueError 由下面的 except 算成不去
                    continue
                if resp.status != 200:
                    return Fetched(None, f"HTTP {resp.status}", _status_kind(resp.status), resp.status, content_type,
                                   current)
                declared = getattr(resp, "content_length", None)
                if declared and declared > max_bytes and not truncate:
                    return Fetched(None, f"太大（{declared / 1024 / 1024:.1f} MB）", "too_big", resp.status, content_type,
                                   current)
                data = await read_capped(resp, max_bytes, truncate)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            if isinstance(getattr(exc, "os_error", None), InternalAddressError):
                return Fetched(None, "主機解析到內部網路位址", "refused", final_url=current)
            if isinstance(exc, ValueError):         # 含 aiohttp 的 InvalidURL：網址本身就不對，再試也一樣
                return Fetched(None, f"網址格式不對（{type(exc).__name__}）", "refused", final_url=current)
            return Fetched(None, type(exc).__name__, "retry", final_url=current)
        if data is None:
            return Fetched(None, f"太大（超過 {max_bytes / 1024 / 1024:.1f} MB）", "too_big", 200, content_type, current)
        if not data:
            return Fetched(None, "空檔", "retry", 200, content_type, current)
        return Fetched(data, status=200, content_type=content_type, final_url=current)
    return Fetched(None, "轉址太多次", "refused", final_url=current)


async def read_capped(resp, max_bytes: int, truncate: bool = False) -> Optional[bytes]:
    """邊讀邊算，超過上限回 None（`truncate` 時回前 `max_bytes` 個位元組）、剩下的不讀：對方沒先講大小時，
    不能把整個回應先讀進記憶體再算。"""
    chunks: list[bytes] = []
    size = 0
    async for chunk in resp.content.iter_chunked(64 * 1024):
        size += len(chunk)
        if size > max_bytes:
            if not truncate:
                return None
            chunks.append(chunk[:len(chunk) - (size - max_bytes)])
            break
        chunks.append(chunk)
    return b"".join(chunks)


def _status_kind(status: int) -> str:
    return "gone" if 400 <= status < 500 and status not in RETRY_4XX else "retry"
