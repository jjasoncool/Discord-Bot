"""搜尋的來源登記表：每種來源怎麼從 scraper 的資料庫讀出「文件」、這份文件有哪些圖。

架構定位：服務層（`services.search`），只依賴標準庫、bs4（經 `text`、`source_urls`）與 `sys_settings.paths`；不碰搜尋索引。
  上層：`SearchIndex`（同步索引、讀全文）、讀圖（`llm.retrievers.images`，在 bot 行程裡直接用這張表）。
  下層：scraper 的資料庫（唯讀）。

介面：
- `SOURCES`：來源登記表（key → `Source`）；順序就是搜尋結果裡同分時的來源順序。
- `Source.scan`／`load`／`doc_id`：掃變動、讀一份完整文件、算文件編號。
- `Source.thread_keys(con, docs)`：同一個討論串的文件給同一個鍵（搜尋結果同一串只留一篇在前段；只有巴哈有）。
- `Source.image_urls(con, native_key)` → `ImageUrls`：這份文件裡能下載的圖片網址（照出現順序），和名單外各主機有幾張。
- `split_doc_id(doc_id)`：把「來源:編號」拆成（來源, 原生編號）；不認得回 None。
- `allowed_image_url(url)`：讀圖能不能去下載這個網址（主機在 `IMAGE_HOSTS`）；下載時每一次轉址都要再問一次。
- `open_scraper_db(path)`：唯讀開 scraper 的資料庫（欄位用名字取）。
- `ArticleSource.official_texts(con)`／`official_version(con)`：全部官網公告的標題與內文、判斷有沒有變的記號。

規則：
- **加來源＝寫一個 `Source` 子類別並放進 `SOURCES`**；搜尋工具的名稱與參數都不用動（MCP 的 `sources` 參數、
  結果的來源標籤都由這張表產生）。哪個來源的資料在哪個欄位只寫在這裡。
- 文件的定義：可以直接給人一個連結的那一篇。巴哈以「樓層」為單位，編號用 `sn`（樓層唯一編號）；
  `post_id#position` 在資料庫裡有重複，不能當 id。

例外與決策：
- FB 與 PTT 的 `image_urls` 回空清單：FB 的圖片網址幾天就過期，要新的得請爬蟲重開貼文（要等幾分鐘）；
  PTT 的圖只是內文裡的連結，有的要連過去才知道是不是圖。兩者都不是查資料庫就能給出一份可用的清單。
- 巴哈的圖片清單不算進文件的內容 hash：圖換了文件不算變動，所以圖片文字的快取要用圖片網址當鍵。
- `image_urls` 只給名單上的主機能下載（`IMAGE_HOSTS`：巴哈、庫洛的官方與社群、常見的外部圖床、大公司的圖床）、
  名單外的只報主機與張數（上層記下來，看哪台常被用到再決定加不加）：網址出自
  群友的貼文，不限主機就等於讓貼文指定 bot 去連哪一台主機。名單寫固定的主機名稱、只走預設連接埠，不用「某網域底下
  都算」：網域底下只要有一台主機會轉址或被別人接手，名單就形同虛設。下載時每一次轉址也要在名單上
  （`utils.safe_fetch.fetch`），主機名稱解析到內部網路位址也不連。
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, Iterator, Mapping, NamedTuple, Optional

from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from services.search.text import html_to_text
from services.source_urls import OFFICIAL_MEDIA_HOSTS, bahamut_floor_url, official_article_url, official_image_urls
from sys_settings.paths import ARTICLES_DB, sqlite_readonly_uri


@dataclass(frozen=True)
class Doc:
    doc_id: str
    source: str
    title: str
    body: str                 # 正文（原文，未正規化），讀全文時給人看
    url: Optional[str]
    published_at: str         # 'YYYY-MM-DD HH:MM:SS'（UTC+8，照 scraper 存的時間）


@dataclass(frozen=True)
class Change:
    """掃描 scraper 資料庫時看到的一列。內容沒變就不呼叫 `build`（HTML 解析、正規化都省掉）。"""
    doc_id: str
    cursor: tuple[str, int]   # (updated_at, 列 id)，下次從這之後掃
    raw_hash: str
    deleted: bool
    build: Callable[[], Doc] = field(compare=False)


def _hash(*parts) -> str:
    return hashlib.sha1("\x00".join("" if p is None else str(p) for p in parts).encode("utf-8")).hexdigest()


def _ts(value) -> str:
    return str(value or "")[:19]


_INT_KEY = re.compile(r"[0-9]{1,18}")


def _int_key(native_key: str) -> Optional[int]:
    """整數欄位的原生編號（公告編號、FB 的列 id）→ 整數；不是 ASCII 數字、超過 18 位的回 None（沒有這份文件）。
    編號是模型或網址給的：`str.isdigit()` 連上標、圈號數字都收而 `int()` 不收，19 位以上綁進 SQL 會溢位。"""
    return int(native_key) if _INT_KEY.fullmatch(native_key) else None


#: 讀圖只下載這幾台主機上的圖。圖片網址是群友貼文裡寫的，不限主機的話等於讓任何人指定 bot 去連哪一台主機（包含
#: bot 所在的內部網路）。加主機的條件：固定的主機名稱（不收「某網域底下都算」、短網址、會轉到別家的、IP、使用者能
#: 自己開子網域的）、經營者是巴哈、庫洛或大公司、實測直接回圖。各主機在巴哈文章裡的張數與實測記在交接檔的讀圖區塊
IMAGE_HOSTS = frozenset({
    # 巴哈自己的：im 會轉到 p2，兩台都要在名單上轉址才走得通
    "truth.bahamut.com.tw", "im.bahamut.com.tw", "p2.bahamut.com.tw",
    # 常見的外部圖床；meee.com.tw 會轉到 i.meee.com.tw。meee 是例外：經營者小、和還沒加的免費小圖床同一類
    # （網域易主的話，接手的人決定下載到的位元組與圖上的字），留著是因為巴哈文章裡很常見
    "i.imgur.com", "i.meee.com.tw", "meee.com.tw",
    # 庫洛的社群（庫街區）
    "prod-alicdn-community.kurobbs.com",
    # 大公司的圖床：X、Google Blogger、Flickr、Plurk、阿里巴巴
    "pbs.twimg.com", "blogger.googleusercontent.com", "live.staticflickr.com", "images.plurk.com", "img.alicdn.com",
    # 日本遊戲媒體法米通、電擊的圖床（路徑是 /camion/files/famitsu/、/camion/files/dengeki/）：巴哈轉貼的訪談與劇情介紹
    # 用它；圖是編輯放的、不是匿名上傳
    "cimg.kgl-systems.io",
}) | OFFICIAL_MEDIA_HOSTS


def allowed_image_url(url) -> bool:
    """這個網址能不能去下載：https、主機在 `IMAGE_HOSTS`、預設連接埠，沒有帳號密碼、空白與反斜線。
    下載時每一次轉址都要再過一次，不然名單上的主機一轉址就能把 bot 帶到別處。
    只收 https：路上能改流量的人改得了 http 回來的圖，圖上的字會當成那篇文章（可能是官方公告）的內容；
    資料庫裡的圖片網址全是 https，名單上的主機也都有 https。"""
    if not isinstance(url, str) or not url.startswith("https://") or any(c in url for c in "\\ \n\t\r"):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:          # 連接埠不是數字之類的壞網址
        return False
    if parts.username is not None or parts.password is not None:
        return False
    if port is not None and port != 443:
        return False
    return (parts.hostname or "") in IMAGE_HOSTS


class ImageUrls(NamedTuple):
    """一份文件的圖片網址。`urls`：能下載的，去掉重複、照出現順序。`refused`：名單外的圖在哪台主機、各幾張
    （重複的只算一次；不是 https 的連通訊協定一起寫，例如 `http://主機`），給上層記下來、決定要不要加主機。"""
    urls: list[str]
    refused: dict[str, int]


def _refused_label(url: str) -> str:
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        host = None
    if not host:
        return "（壞網址）"
    return host if parts.scheme == "https" else f"{parts.scheme}://{host}"


def _downloadable(urls) -> ImageUrls:
    """分成可以去下載的圖片網址（`allowed_image_url`）與名單外的；不是字串的項目不算圖。"""
    kept: dict[str, None] = {}
    refused: dict[str, None] = {}
    for url in urls:
        if allowed_image_url(url):
            kept.setdefault(url, None)
        elif isinstance(url, str) and url.strip():
            refused.setdefault(url, None)
    return ImageUrls(list(kept), dict(Counter(_refused_label(url) for url in refused)))


class Source:
    key: str
    label: str
    official: bool
    table: str

    def doc_id(self, row) -> str:
        """文件編號只在這裡算：掃描比對與寫入索引用的是同一個，才不會重複收錄。"""
        raise NotImplementedError

    def scan(self, con: sqlite3.Connection, cursor: tuple[str, int]) -> Iterator[Change]:
        raise NotImplementedError

    def load(self, con: sqlite3.Connection, native_key: str) -> Optional[tuple[Doc, str]]:
        """讀一份完整文件與附加內容（推文、留言）；找不到回 None。"""
        raise NotImplementedError

    def image_urls(self, con: sqlite3.Connection, native_key: str) -> ImageUrls:
        """這份文件裡能下載的圖片網址，照出現順序；沒有圖、找不到文件、這種來源列不出來都回空的。"""
        return ImageUrls([], {})

    def thread_keys(self, con: sqlite3.Connection, docs: Mapping[str, Optional[str]]) -> dict[str, str]:
        """`docs`（原生編號 → 索引裡的網址）裡同一個討論串的給同一個鍵；沒有討論串的來源、查不到的文件不在回傳裡
        （各自算一串）。"""
        return {}

    def _changed_rows(self, con, cursor, columns: str):
        updated, row_id = cursor
        # updated_at 可能相同（同一輪寫入），所以游標帶列 id 才不會漏也不會重複。
        # 寫成 (updated_at, id) 成組比較、欄位不包函式，才用得上 scraper 的 (updated_at, id) 索引
        # （2026-10-09 直接在 articles.db 建立，scraper 的 db/models.py 有宣告），直接跳到游標之後：原本每次同步都整張表掃過，
        # 巴哈就算沒有變動也讀 120 MB，快取被擠掉後一次同步要 20 秒以上。
        # updated_at 是空的列撈不到：scraper 建立時就給值（ORM default），目前也沒有空值
        return con.execute(
            f"SELECT {columns}, id AS _row_id, updated_at AS _updated FROM {self.table}"
            " WHERE (updated_at, id) > (?, ?) ORDER BY updated_at, id",
            (updated, row_id),
        )


class ArticleSource(Source):
    key, label, official, table = "article", "官網公告", True, "article_details"

    def doc_id(self, row) -> str:
        return f"article:{row['article_id']}"

    def _doc(self, row) -> Doc:
        return Doc(
            doc_id=self.doc_id(row), source=self.key, title=row["article_title"] or "",
            body=html_to_text(row["article_content"]), url=official_article_url(row["article_id"]),
            published_at=_ts(row["start_time"]),
        )

    def scan(self, con, cursor):
        for row in self._changed_rows(con, cursor, "article_id, article_title, article_content, start_time"):
            yield Change(self.doc_id(row), (row["_updated"], row["_row_id"]),
                         _hash(row["article_title"], row["article_content"], row["start_time"]), False,
                         lambda row=row: self._doc(row))

    def load(self, con, native_key):
        article_id = _int_key(native_key)
        if article_id is None:
            return None
        row = con.execute("SELECT article_id, article_title, article_content, start_time FROM article_details"
                          " WHERE article_id = ?", (article_id,)).fetchone()
        return (self._doc(row), "") if row else None

    def image_urls(self, con, native_key):
        article_id = _int_key(native_key)
        if article_id is None:
            return ImageUrls([], {})
        row = con.execute("SELECT article_content FROM article_details WHERE article_id = ?",
                          (article_id,)).fetchone()
        return _downloadable(official_image_urls(row["article_content"])) if row else ImageUrls([], {})

    def official_version(self, con: sqlite3.Connection) -> tuple[int, str]:
        """公告有沒有新增或修改過的記號（篇數, 最後修改時間）：一樣就不必重讀全部內文。"""
        row = con.execute("SELECT COUNT(*) AS n, MAX(updated_at) AS latest FROM article_details").fetchone()
        return int(row["n"] or 0), str(row["latest"] or "")

    def official_texts(self, con: sqlite3.Connection) -> Iterator[str]:
        """每篇官網公告的標題與內文（純文字）。官方的寫法是專有名詞的準據。"""
        for row in con.execute("SELECT article_title, article_content FROM article_details"):
            yield f"{row['article_title'] or ''}\n{html_to_text(row['article_content'])}"


class FacebookSource(Source):
    key, label, official, table = "fb", "官方 FB", True, "fb_posts"

    def doc_id(self, row) -> str:
        return f"fb:{row['_row_id']}"

    def _doc(self, row) -> Doc:
        text = row["text"] or ""
        first_line = next((line.strip() for line in text.splitlines() if line.strip()), "")
        return Doc(
            doc_id=self.doc_id(row), source=self.key, title=first_line[:60], body=text,
            url=row["url"] or row["pfbid_url"], published_at=_ts(row["timestamp"]),
        )

    def scan(self, con, cursor):
        for row in self._changed_rows(con, cursor, "text, url, pfbid_url, timestamp"):
            yield Change(self.doc_id(row), (row["_updated"], row["_row_id"]),
                         _hash(row["text"], row["url"], row["pfbid_url"], row["timestamp"]), False,
                         lambda row=row: self._doc(row))

    def load(self, con, native_key):
        row_id = _int_key(native_key)
        if row_id is None:
            return None
        row = con.execute("SELECT id AS _row_id, text, url, pfbid_url, timestamp FROM fb_posts WHERE id = ?",
                          (row_id,)).fetchone()
        return (self._doc(row), "") if row else None


class PttSource(Source):
    key, label, official, table = "ptt", "PTT", False, "ptt_posts"

    def doc_id(self, row) -> str:
        return f"ptt:{row['article_id']}"

    def _doc(self, row) -> Doc:
        return Doc(
            doc_id=self.doc_id(row), source=self.key, title=row["title"] or "",
            body=row["content"] or "", url=row["url"], published_at=_ts(row["published_at"]),
        )

    def scan(self, con, cursor):
        # 推文第一版不進索引（短、雜、量大），讀全文時才附上；所以推文變了不必重建
        for row in self._changed_rows(con, cursor, "article_id, title, content, url, published_at"):
            yield Change(self.doc_id(row), (row["_updated"], row["_row_id"]),
                         _hash(row["title"], row["content"], row["url"], row["published_at"]), False,
                         lambda row=row: self._doc(row))

    def load(self, con, native_key):
        row = con.execute("SELECT article_id, title, content, url, published_at, comments_json FROM ptt_posts"
                          " WHERE article_id = ?", (native_key,)).fetchone()
        if not row:
            return None
        return self._doc(row), _format_ptt_pushes(row["comments_json"])


def _format_ptt_pushes(raw: Optional[str]) -> str:
    try:
        pushes = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return ""
    lines = [f"{p.get('tag', '')} {p.get('user', '')}: {p.get('content', '')} ({p.get('time', '')})".strip()
             for p in pushes if isinstance(p, dict)]
    return ("【推文】\n" + "\n".join(lines)) if lines else ""


class BahamutSource(Source):
    key, label, official, table = "bahamut", "巴哈姆特", False, "bahamut_posts"

    def doc_id(self, row) -> str:
        # 樓層唯一編號；post_id#position 在資料庫裡有重複
        return f"bahamut:{row['sn']}"

    _COLUMNS = "board_id, post_id, sn, position, title, content, url, published_at, is_deleted"

    def _thread_titles(self, con, post_ids) -> dict[str, str]:
        titles: dict[str, str] = {}
        ids = sorted(set(post_ids))
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            marks = ",".join("?" * len(chunk))
            for post_id, title in con.execute(
                    f"SELECT post_id, title FROM bahamut_posts WHERE position = 1 AND post_id IN ({marks})", chunk):
                if title and not titles.get(post_id):
                    titles[post_id] = title
        return titles

    def _doc(self, row, thread_title: str) -> Doc:
        position = row["position"] or 1
        own_title = row["title"] or ""
        # 回覆樓層沒有自己的標題：標題用討論串標題（也會進索引），只靠討論串標題才提到的詞也搜得到
        title = f"{thread_title or own_title}（{position} 樓）" if position > 1 else (own_title or thread_title)
        return Doc(
            doc_id=self.doc_id(row), source=self.key, title=title, body=row["content"] or "",
            url=bahamut_floor_url(row["board_id"], row["sn"]) or row["url"],
            published_at=_ts(row["published_at"]),
        )

    def scan(self, con, cursor):
        # scraper 每輪都會更新「最後看到時間」，updated_at 一天變動上萬列；內容 hash 沒變的就跳過。
        # 分批讀：第一次建索引要掃十萬列，一次全讀進記憶體太大
        result = self._changed_rows(con, cursor, self._COLUMNS)
        while rows := result.fetchmany(2000):
            titles = self._thread_titles(con, [r["post_id"] for r in rows if (r["position"] or 1) > 1])
            for row in rows:
                thread_title = titles.get(row["post_id"], "")
                yield Change(self.doc_id(row), (row["_updated"], row["_row_id"]),
                             _hash(row["title"], row["content"], row["position"], thread_title),
                             bool(row["is_deleted"]),
                             lambda row=row, thread_title=thread_title: self._doc(row, thread_title))

    def load(self, con, native_key):
        row = con.execute(f"SELECT id AS _row_id, {self._COLUMNS} FROM bahamut_posts WHERE sn = ?"
                          " AND COALESCE(is_deleted, 0) = 0", (native_key,)).fetchone()
        if not row:
            return None
        thread_title = self._thread_titles(con, [row["post_id"]]).get(row["post_id"], "")
        comments = con.execute("SELECT user_name, content FROM bahamut_post_comments WHERE parent_sn = ?"
                               " ORDER BY published_at, id", (native_key,)).fetchall()
        lines = [f"{c['user_name'] or ''}: {c['content'] or ''}" for c in comments]
        extras = ("【留言】\n" + "\n".join(lines)) if lines else ""
        return self._doc(row, thread_title), extras

    def thread_keys(self, con, docs):
        # 唯一索引是 (board_id, sn)，只用 sn 查要掃整張表：看板從樓層網址（`bahamut_floor_url`）讀
        by_board: dict[str, list[str]] = {}
        for sn, url in docs.items():
            board = parse_qs(urlsplit(url or "").query).get("bsn", [""])[0]
            if board:
                by_board.setdefault(board, []).append(sn)
        keys: dict[str, str] = {}
        for board, sns in by_board.items():
            for start in range(0, len(sns), 500):
                chunk = sns[start:start + 500]
                for sn, post_id in con.execute(
                        f"SELECT sn, post_id FROM bahamut_posts WHERE board_id = ? AND sn IN ({','.join('?' * len(chunk))})",
                        (board, *chunk)):
                    keys[str(sn)] = f"{board}:{post_id}"
        return keys

    def image_urls(self, con, native_key):
        row = con.execute("SELECT content_images_json FROM bahamut_posts WHERE sn = ?"
                          " AND COALESCE(is_deleted, 0) = 0", (native_key,)).fetchone()
        if not row:
            return ImageUrls([], {})
        try:
            urls = json.loads(row["content_images_json"] or "[]")
        except (TypeError, ValueError):
            return ImageUrls([], {})
        return _downloadable(urls if isinstance(urls, list) else [])


#: 來源登記表。順序就是搜尋結果裡同分時的來源順序（官方在前）。
SOURCES: dict[str, Source] = {s.key: s for s in (ArticleSource(), FacebookSource(), PttSource(), BahamutSource())}


def split_doc_id(doc_id: Optional[str], sources: Optional[dict[str, Source]] = None) -> Optional[tuple[Source, str]]:
    """「來源:編號」→（來源, 原生編號）；來源不認得或編號是空的回 None。文件編號怎麼拆只寫在這裡。"""
    source_key, _, native_key = (doc_id or "").partition(":")
    source = (SOURCES if sources is None else sources).get(source_key)
    return (source, native_key) if source and native_key else None


def open_scraper_db(path: Path = ARTICLES_DB) -> sqlite3.Connection:
    """唯讀開 scraper 的資料庫，欄位用名字取（連線字串與理由在 `sys_settings.paths`）。檔案不在就丟 FileNotFoundError。"""
    if not Path(path).exists():
        raise FileNotFoundError(f"找不到 scraper 的資料庫：{path}")
    con = sqlite3.connect(sqlite_readonly_uri(path), uri=True, timeout=30)
    con.row_factory = sqlite3.Row
    return con
