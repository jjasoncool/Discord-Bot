"""文件有哪些圖、官網公告怎麼取圖片網址（`services.search.sources`、`services.source_urls`）。

守的底線：
  - 巴哈讀那一樓自己的圖片清單、官網公告讀內文的 `<img>`；FB 與 PTT 回空清單
  - 只回已知圖床上的圖：貼文裡寫的其他主機（含內部服務的名稱）不回；名單是固定的主機名稱，
    同網域的其他主機、帳號密碼夾帶、改連接埠、結尾多一個點這類偽裝都擋；只收 https
  - 被刪的樓層、壞掉的 JSON、找不到的文件都回空清單，不往外丟；scraper 的資料庫檔不在才丟 FileNotFoundError
  - split_doc_id 只認登記過的來源；公告的相對路徑補成完整網址（/ 開頭和不帶斜線的補官方媒體站，// 開頭的補 https:）
  - 讀完 scraper 的資料庫不留下任何寫入

執行：
    cd src && python -m unittest test.test_source_images -v
"""
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from services.search.sources import (  # noqa: E402
    IMAGE_HOSTS, SOURCES, ArticleSource, allowed_image_url, open_scraper_db, split_doc_id,
)
from services.source_urls import OFFICIAL_MEDIA_BASE, OFFICIAL_MEDIA_HOSTS, official_image_urls  # noqa: E402

SCHEMA = """
CREATE TABLE article_details (id INTEGER PRIMARY KEY, article_id INTEGER, article_title TEXT,
    article_content TEXT, start_time DATETIME, updated_at DATETIME);
CREATE TABLE bahamut_posts (id INTEGER PRIMARY KEY, board_id TEXT, post_id TEXT, sn TEXT, position INTEGER,
    title TEXT, url TEXT, published_at DATETIME, content TEXT, content_images_json TEXT, is_deleted BOOLEAN,
    updated_at DATETIME);
CREATE TABLE ptt_posts (id INTEGER PRIMARY KEY, article_id TEXT, title TEXT, url TEXT, content TEXT,
    published_at DATETIME, comments_json TEXT, updated_at DATETIME);
CREATE TABLE fb_posts (id INTEGER PRIMARY KEY, text TEXT, url TEXT, pfbid_url TEXT, timestamp DATETIME, updated_at DATETIME);
"""

BAHA = "https://truth.bahamut.com.tw/s01/202611/forum/74934/"


class SourceImagesTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "articles.db"
        with closing(sqlite3.connect(self.path)) as con:
            con.executescript(SCHEMA)
            con.execute("INSERT INTO article_details (article_id, article_title, article_content, updated_at) VALUES (?,?,?,?)",
                        (4930, "版本公告", '<p>聲骸「無常凶鷺」上線</p><img src="https://hw-media-cdn-mingchao.kurogame.com/a.jpg">'
                               '<img src="/rel/b.png"><img src="https://evil.example/c.png">'
                               '<img src="https://evil.kurogame.com/d.png">', "2026-11-01 00:00:02"))
            con.execute("INSERT INTO article_details (article_id, article_title, article_content, updated_at) VALUES (?,?,?,?)",
                        (4931, "沒有圖的公告", "<p>只有文字</p>", "2026-11-01 00:00:05"))
            # 巴哈樓層各一種情況：149044 正常（夾重複、內部服務、名單外主機、不是字串）、149045 已刪、
            # 149046 壞 JSON、149047 沒有圖片清單、149048 沒有一張收得下
            rows = [
                ("149044", json.dumps([BAHA + "1.JPG", BAHA + "2.JPG", "https://i.imgur.com/x.png", BAHA + "1.JPG",
                                       "http://pgvector:5432/", "https://unknown-host.example/y.png", 7]), 0),
                ("149045", json.dumps([BAHA + "deleted.JPG"]), 1),
                ("149046", "{不是 JSON", 0),
                ("149047", None, 0),
                ("149048", json.dumps(["https://iili.io/a.png", "https://iili.io/a.png", "http://i.imgur.com/b.png",
                                       "https://:x/", "  "]), 0),
            ]
            for sn, images, deleted in rows:
                con.execute("INSERT INTO bahamut_posts (board_id, post_id, sn, position, title, content, content_images_json,"
                            " is_deleted, updated_at) VALUES ('74934', '1', ?, 1, '攻略', '內文', ?, ?, '2026-11-01')",
                            (sn, images, deleted))
            con.execute("INSERT INTO ptt_posts (article_id, title, content) VALUES ('M.1', '標題', '圖 https://i.imgur.com/a.jpg')")
            con.execute("INSERT INTO fb_posts (text) VALUES ('貼文')")
            con.commit()

    def tearDown(self):
        self._tmp.cleanup()

    def listed(self, doc_id: str):
        source, native_key = split_doc_id(doc_id)
        with closing(open_scraper_db(self.path)) as con:
            return source.image_urls(con, native_key)

    def images(self, doc_id: str) -> list[str]:
        return self.listed(doc_id).urls

    def test_bahamut_floor_lists_its_own_images_in_order_without_duplicates(self):
        self.assertEqual(self.images("bahamut:149044"), [BAHA + "1.JPG", BAHA + "2.JPG", "https://i.imgur.com/x.png"])

    def test_hosts_outside_the_known_image_hosts_are_not_returned(self):
        urls = self.images("bahamut:149044")
        self.assertFalse(any("pgvector" in url or "unknown-host" in url for url in urls))
        self.assertFalse(any("evil" in url for url in self.images("article:4930")))

    def test_deleted_floor_broken_json_and_missing_document_give_nothing(self):
        for doc_id in ("bahamut:149045", "bahamut:149046", "bahamut:149047", "bahamut:999999", "article:1", "article:abc"):
            self.assertEqual(self.images(doc_id), [], doc_id)

    def test_official_article_reads_img_tags_and_completes_relative_paths(self):
        self.assertEqual(self.images("article:4930"),
                         ["https://hw-media-cdn-mingchao.kurogame.com/a.jpg", OFFICIAL_MEDIA_BASE + "/rel/b.png"])

    def test_facebook_and_ptt_list_no_images(self):
        self.assertEqual(self.images("ptt:M.1"), [])
        self.assertEqual(self.images("fb:1"), [])

    def test_split_doc_id_knows_only_registered_sources(self):
        source, native_key = split_doc_id("bahamut:149044")
        self.assertIs(source, SOURCES["bahamut"])
        self.assertEqual(native_key, "149044")
        for bad in ("", None, "bahamut:", "nosuch:1", "149044"):
            self.assertIsNone(split_doc_id(bad), bad)

    def test_official_texts_and_version(self):
        """官網公告的純文字，與判斷公告有沒有變的記號（篇數, 最後修改時間）。"""
        source = ArticleSource()
        with closing(open_scraper_db(self.path)) as con:
            self.assertEqual(source.official_version(con), (2, "2026-11-01 00:00:05"))
            texts = list(source.official_texts(con))
        self.assertEqual(len(texts), 2)
        self.assertIn("「無常凶鷺」", texts[0])
        self.assertNotIn("<img", texts[0])

    def test_reading_leaves_the_scraper_database_untouched(self):
        before = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.images("bahamut:149044")
        self.images("article:4930")
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(), before)
        self.assertFalse(Path(str(self.path) + "-wal").exists())

    def test_images_on_hosts_outside_the_list_are_counted_by_host(self):
        # 名單外的圖不給下載，但要報出在哪台主機、幾張：上層記下來才看得出哪台值得加；同一張貼兩次只算一次、
        # 不是 https 的寫出通訊協定（不然看起來像名單上的主機被擋）、不是字串的項目不算圖
        self.assertEqual(self.listed("bahamut:149044").refused, {"http://pgvector": 1, "unknown-host.example": 1})
        self.assertEqual(self.listed("bahamut:149048").refused, {"iili.io": 1, "http://i.imgur.com": 1, "（壞網址）": 1})
        self.assertEqual(self.listed("bahamut:149048").urls, [])
        self.assertEqual(self.listed("bahamut:149045").refused, {})       # 已刪除的樓層什麼都不報
        self.assertEqual(self.listed("article:abc").refused, {})

    def test_missing_database_is_reported_as_missing_file(self):
        with self.assertRaises(FileNotFoundError):
            open_scraper_db(Path(self._tmp.name) / "nope.db")


class AllowedImageUrlTest(unittest.TestCase):
    def test_game_media_image_host_is_allowed_by_exact_host_only(self):
        # 法米通、電擊的訪談與劇情介紹圖在這台；名單寫固定主機，同網域的其他主機不算
        self.assertTrue(allowed_image_url("https://cimg.kgl-systems.io/camion/files/famitsu/51303/a5c2.jpg"))
        self.assertFalse(allowed_image_url("https://camion.kgl-systems.io/camion/files/famitsu/51303/a5c2.jpg"))
        self.assertFalse(allowed_image_url("https://kgl-systems.io/a.jpg"))

    def test_known_hosts_on_default_ports(self):
        self.assertTrue(OFFICIAL_MEDIA_HOSTS <= IMAGE_HOSTS)
        for host in sorted(IMAGE_HOSTS):
            with self.subTest(host=host):
                self.assertTrue(allowed_image_url(f"https://{host}/a/b.png?x=1"))
        for url in ("https://truth.bahamut.com.tw:443/a.JPG", "https://TRUTH.bahamut.com.tw/a.JPG"):
            with self.subTest(url=url):
                self.assertTrue(allowed_image_url(url))

    def test_plain_http_is_refused(self):
        """路上能改流量的人改得了 http 回來的圖，圖上的字會當成那篇文章的內容。"""
        for url in ("http://truth.bahamut.com.tw/a.JPG", "http://i.imgur.com:80/a.png",
                    "http://hw-media-cdn-mingchao.kurogame.com/a.png", "https://i.imgur.com:80/a.png"):
            with self.subTest(url=url):
                self.assertFalse(allowed_image_url(url))

    def test_disguised_and_unknown_urls_are_refused(self):
        for url in (
                "https://evil.kurogame.com/a.png",                      # 同網域的其他主機
                "https://wutheringwaves-dc.kurogames-global.com/a.png",
                "https://cdn.kurogames.com/a.png",
                "https://truth.bahamut.com.tw.evil.example/a.png",      # 名單上的名字只是前半段
                "https://truth.bahamut.com.tw@evil.example/a.png",      # 帳號欄位夾帶，真正連的是後面
                "https://user:pw@truth.bahamut.com.tw/a.png",
                "https://evil.example/#@truth.bahamut.com.tw/a.png",
                "https://truth.bahamut.com.tw./a.png",                  # 結尾多一個點
                "https://truth.bahamut.com.tw:8443/a.png",
                "https://truth.bahamut.com.tw:443x/a.png",
                "ftp://truth.bahamut.com.tw/a.png",
                "file:///etc/passwd",
                "https://127.0.0.1/a.png",
                "http://pgvector:5432/",
                "https://truth.bahamut.com.tw/a b.png",
                "https://truth.bahamut.com.tw\\@evil.example/a.png",
                "//truth.bahamut.com.tw/a.png",
                "https://imgur.com/abcdef",                            # imgur 的網頁，不是圖檔
                "https://files.catbox.moe/a.png",                      # 匿名、什麼檔案都能放的空間
                "",
                None,
                7,
        ):
            with self.subTest(url=url):
                self.assertFalse(allowed_image_url(url))


class OfficialImageUrlsTest(unittest.TestCase):
    def test_order_and_relative_forms(self):
        html = ('<p>a</p><img src="https://x/a.png"><img data-x="1"><img src=""><img src="//cdn/b.jpg">'
                '<img src="/c/d.png"><img src="e.png"><img src=\'https://y/f.webp\'>')
        self.assertEqual(official_image_urls(html), [
            "https://x/a.png", "https://cdn/b.jpg", OFFICIAL_MEDIA_BASE + "/c/d.png", OFFICIAL_MEDIA_BASE + "/e.png",
            "https://y/f.webp"])

    def test_empty_input(self):
        self.assertEqual(official_image_urls(None), [])
        self.assertEqual(official_image_urls("<p>沒有圖</p>"), [])


if __name__ == "__main__":
    unittest.main()
