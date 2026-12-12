"""群友的名字與 prompt 裡的「名字對照」（llm/persona/member_names.py 與白天的人物卡）。

真實案例：糯糯的伺服器暱稱「糯糯 弗糯糯」、全域名稱「一野shout死你」，群裡叫他一野；柔柔喵的
「阿喵」只在自介與印象裡有。名字只看一處，模型就對不到「一野」是誰。

守的底線：
- Discord 名字收顯示名稱、伺服器暱稱、全域名稱，不收帳號名（聊天畫面看不到）
- 送出前拿掉錨點的名單：伺服器現在的成員加上 bot 自己，帳號名也收；回覆裡沒有像錨點的地方就不讀成員名單；
  名字裡有簡體、日文字形的，回覆先經 model_text 換過字形還是認得出來（同一行有假名不換時也認得）
- 主名字＝Discord 顯示名稱：人物卡標籤跟聊天行用同一個名字
- 名字對照只列這次出現、而且有其他叫法的人；其他叫法來自 Discord、自介、印象；查不到自介
  印象時仍列 Discord 的名字
- 問句裡的「一野」對得到糯糯（名字的一段或一段的開頭；不分大小寫），常見詞不會對到名字裡
  剛好含它的人
- /askai 與插話的找人查詢會帶上 Discord 名字對到的人
- 要送出網的查詢字：有識別碼（#尾碼、<@…>、長數字、email）或含群友的名字就擋下來（中文名字在任何位置都算、
  英文名字要整個字；純英數短於 3 字的片段不算）；正常的查詢不擋
- 要讀的網址：百分比編碼（編兩次的也算）與 + 解開後，有群友的名字、<@…>、email 就擋；文章編號、日期、時間戳、
  頁內錨點、套件版本號這類長數字與 `#數字` 不算

執行：
    cd src && python -m unittest test.test_member_names -v
"""

import contextlib
import logging
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.persona import member_names as mn  # noqa: E402
from utils import chinese_text  # noqa: E402

HAS_OPENCC = chinese_text.opencc_converter("s2t.json") is not None

NUONUO = "100000000000001234"
MEOW = "200000000000004635"
SUPER = "300000000000000212"
NAMES = {
    NUONUO: ["糯糯 弗糯糯", "一野shout死你"],
    MEOW: ["❤️柔柔喵❤️-時渺"],
    SUPER: ["super"],
}


class FakeStore:
    def __init__(self, aliases=None, fail=False):
        self.aliases, self.fail = aliases or {}, fail

    def aliases_for_users(self, *, guild_id, user_ids):
        if self.fail:
            raise RuntimeError("db down")
        return {u: a for u, a in self.aliases.items() if u in user_ids}


class DiscordNamesTests(unittest.TestCase):
    def test_names_from_guild_skip_the_username(self):
        member = SimpleNamespace(id=int(NUONUO), display_name="糯糯 弗糯糯", nick="糯糯 弗糯糯",
                                 global_name="一野shout死你", name="one_shout321")
        plain = SimpleNamespace(id=int(SUPER), display_name="super", nick=None, global_name=None, name="super")
        bot = SimpleNamespace(id=9, display_name="漂泊者", nick=None, global_name=None, name="bot", bot=True)
        self.assertEqual(mn.member_names_from_guild(SimpleNamespace(members=[member, plain, bot])),
                         {NUONUO: ["糯糯 弗糯糯", "一野shout死你"], SUPER: ["super"]}, "bot 不收")

    def test_merge_splits_listed_nicknames(self):
        self.assertEqual(mn.merge_names(["❤️柔柔喵❤️-時渺"], ["柔喵, 阿喵", "阿喵", ""]),
                         ["❤️柔柔喵❤️-時渺", "柔喵", "阿喵"])

    def test_discord_names_are_never_split(self):
        """實測顯示名稱「Biboolater-只剩我沒6命愛彌斯/緋雪/心了」被拆出「緋雪」「心了」。"""
        name = "Biboolater-只剩我沒6命愛彌斯/緋雪/心了"
        self.assertEqual(mn.merge_names([name, "Biboolater"]), [name, "Biboolater"])


class AnchorRosterTests(unittest.TestCase):
    """送出前拿掉錨點用的名單：從 bot 的成員快取讀，bot 自己也在裡面（模型會照抄它自己的錨點）。"""

    def setUp(self):
        from llm.preprocess import person_anchor
        self.enterContext(mock.patch.object(person_anchor, "_extended", {}))   # 別的測試的撞號名單不帶進來

    def test_roster_has_every_discord_name_and_the_bot_itself(self):
        member = SimpleNamespace(id=int(NUONUO), display_name="糯糯 弗糯糯", nick="糯糯 弗糯糯",
                                 global_name="一野shout死你", name="one_shout321")
        me = SimpleNamespace(id=9999, display_name="琇紫", nick="琇紫", global_name=None, name="Violette", bot=True)
        self.assertEqual({NUONUO: ["糯糯 弗糯糯", "一野shout死你", "one_shout321"], "9999": ["琇紫", "Violette"]},
                         mn.anchor_names_from_guild(SimpleNamespace(members=[member], me=me)))
        self.assertEqual({}, mn.anchor_names_from_guild(None), "沒有伺服器（私訊）就沒有名單")

    def test_strip_reply_anchors_uses_the_guild_roster(self):
        guild = SimpleNamespace(members=[SimpleNamespace(id=int(NUONUO), display_name="糯糯", name="nuo")],
                                me=SimpleNamespace(id=int(MEOW), display_name="琇紫", name="Violette"))
        self.assertEqual(f"糯糯 跟 <@{MEOW}>", mn.strip_reply_anchors("@糯糯#1234 跟 琇紫#4635", guild, mention_ids=[MEOW]))

    @unittest.skipUnless(HAS_OPENCC, "容器裡沒有 opencc")
    def test_the_roster_also_has_the_names_as_model_text_writes_them(self):
        member = SimpleNamespace(id=int(NUONUO), display_name="小鸟", nick=None, global_name="桜ちゃん", name="bird")
        self.assertEqual({NUONUO: ["小鸟", "桜ちゃん", "bird", "小鳥"]},
                         mn.anchor_names_from_guild(SimpleNamespace(members=[member], me=None)),
                         "有假名的名字 model_text 不換，不另收")

    @unittest.skipUnless(HAS_OPENCC, "容器裡沒有 opencc")
    def test_names_with_simplified_or_japanese_glyphs_are_still_recognized_after_model_text(self):
        bird = SimpleNamespace(id=int(NUONUO), display_name="小鸟", name="bird")        # 尾碼 1234
        sakura = SimpleNamespace(id=int(MEOW), display_name="桜", name="sakura")        # 尾碼 4635
        crane = SimpleNamespace(id=int(SUPER), display_name="白鶴", name="crane")       # 尾碼 0212：名字本來就是繁體
        guild = SimpleNamespace(members=[bird, sakura, crane], me=None)

        def send(reply):
            # 四條送出路都是這個順序：先換字形，再拿錨點
            with mock.patch.object(chinese_text, "_record_model_text"):
                return mn.strip_reply_anchors(chinese_text.model_text(reply, feature="test"), guild)

        self.assertEqual("小鳥 今天好吵", send("小鸟#1234 今天好吵"), "名字的簡體字形在回覆裡已經被換掉")
        self.assertEqual("櫻 好可愛", send("桜#4635 好可愛"))
        self.assertEqual("桜 かわいい", send("桜#4635 かわいい"), "有假名的行不換字形，原樣的名字對得上")
        self.assertEqual("白鶴 來了", send("白鹤#0212 來了"), "模型把繁體名字寫成簡體，換回來就是原名")

    def test_no_anchor_means_the_member_list_is_not_read(self):
        class Guild:
            @property
            def members(self):
                raise AssertionError("沒有錨點不該讀成員名單")
            me = None

        self.assertEqual("#12 接這則，沒有錨點", mn.strip_reply_anchors("#12 接這則，沒有錨點", Guild()))


class MatchMembersTests(unittest.TestCase):
    def test_nickname_from_the_global_name_finds_the_person(self):
        self.assertEqual(mn.match_members(NAMES, ["一野", "最近", "幹嘛"]), [NUONUO])

    def test_case_does_not_matter(self):
        self.assertEqual(mn.match_members(NAMES, ["super"]), [SUPER])
        self.assertEqual(mn.match_members({SUPER: ["Super"]}, ["super"]), [SUPER])

    def test_decorated_names_match_by_start_but_not_by_symbol_pieces(self):
        """實測顯示名稱「Biboolater-只剩我沒6命愛彌斯/緋雪/心了」：照符號拆會拆出「緋雪」（遊戲角色），
        問「緋雪什麼時候復刻」就被當成在講他。「❤️柔柔喵❤️-時渺」去掉開頭表情才比得到「柔柔喵」。"""
        names = {"8": ["Biboolater-只剩我沒6命愛彌斯/緋雪/心了"], MEOW: ["❤️柔柔喵❤️-時渺"]}
        self.assertEqual(mn.match_members(names, ["緋雪", "復刻"]), [])
        self.assertEqual(mn.match_members(names, ["biboolater"]), ["8"])
        self.assertEqual(mn.match_members(names, ["柔柔喵"]), [MEOW])

    def test_prefix_counts_only_at_a_word_boundary(self):
        """拿真實訊息試過，沒看邊界時大多是誤中：「沒有」→「阿夢 - 沒有傘的孩子」、
        「丹瑾」（遊戲角色）→「丹瑾偶遇全息…」、「su」「mon」→ super、Just Monika。"""
        names = {"1": ["阿夢 - 沒有傘的孩子"], "2": ["丹瑾偶遇全息辛吉勒姆"], "3": ["super"], "4": ["Just Monika"]}
        self.assertEqual(mn.match_members(names, ["沒有", "丹瑾", "su", "mon", "mo"]), [])
        self.assertEqual(mn.match_members(names, ["monika"]), ["4"], "整段相等照算")

    def test_common_words_inside_a_name_do_not_match(self):
        """「我最近很忙」這種名字裡剛好有「最近」——問句切出來的詞很雜，不能任意子字串都算。"""
        self.assertEqual(mn.match_members({"9": ["我最近很忙"]}, ["最近"]), [])
        self.assertEqual(mn.match_members({"9": ["大佬"]}, ["這個大佬好強"]), [],
                         "問句候選詞比名字長（整句也是候選）時不算——不然名字是常見詞的人每句都被點到")


class QueryGuardTests(unittest.TestCase):
    """送出網前的查詢字檢查（`query_names_member`）。"""

    PARTS = mn.name_parts(["糯糯 弗糯糯", "一野shout死你", "Rie", "or", "❤️柔柔喵❤️-時渺"])

    def guard(self, query):
        return mn.query_names_member(query, self.PARTS)

    def test_identifiers_are_blocked(self):
        for query in ("糯糯#6490 生日", "<@430244604688990212> 是誰", "430244604688990212 lookup",
                      "someone@example.com 是誰"):
            with self.subTest(query=query):
                self.assertEqual(self.guard(query), "識別碼")

    def test_member_names_are_blocked_wherever_they_appear(self):
        for query in ("糯糯 生日", "肥糯糯生日", "一野 最近 在幹嘛", "Rie 新歌", "柔柔喵 意思"):
            with self.subTest(query=query):
                self.assertEqual(self.guard(query), "群友名字")

    def test_ordinary_queries_pass(self):
        for query in ("颱風 停班停課", "鳴潮 3.7 版本 新角色", "何意味 梗 意思", "sorry 意思", "iPhone 17 新聞"):
            with self.subTest(query=query):
                self.assertIsNone(self.guard(query))

    def test_short_english_fragments_do_not_count(self):
        self.assertIsNone(self.guard("either or 用法"), "「or」這種兩個字母的名字片段不算")


class UrlGuardTests(unittest.TestCase):
    """讀網頁前的網址檢查（`url_names_member`）：網址裡的長數字是文章編號與日期，只認名字、<@…>、email。"""

    PARTS = QueryGuardTests.PARTS

    def guard(self, url):
        return mn.url_names_member(url, self.PARTS)

    def test_article_numbers_dates_and_anchors_pass(self):
        # 這些照查詢字的規則都會被當成識別碼（8 位以上的數字、#數字），搜到的網址四分之一會中
        for url in ("https://www.ptt.cc/bbs/C_Chat/M.1732000000.A.1F2.html",
                    "https://www.ettoday.net/news/20261128/3279896.htm",
                    "https://www.chinatimes.com/realtimenews/20261118001271-260405",
                    "https://www.zhihu.com/question/1932958329321292838",
                    "https://forum.gamer.com.tw/C.php?bsn=74934&snA=11843#12345",
                    "https://cdn.jsdelivr.net/npm/react@18.3.1/umd/react.production.min.js",
                    "https://medium.com/@writer/some-story-1a2b3c"):
            with self.subTest(url=url):
                self.assertIsNone(self.guard(url))

    def test_names_mentions_and_emails_are_caught_even_when_encoded(self):
        cases = (("https://www.google.com/search?q=%E7%B3%AF%E7%B3%AF+%E7%94%9F%E6%97%A5", "群友名字"),   # 糯糯 生日
                 ("https://example.com/a?q=%25E7%25B3%25AF%25E7%25B3%25AF", "群友名字"),               # 編兩次
                 ("https://example.com/users/rie/posts", "群友名字"),
                 ("https://example.com/?who=%3C%40430244604688990212%3E", "識別碼"),
                 ("https://example.com/?mail=someone%40example.com", "識別碼"))
        for url, reason in cases:
            with self.subTest(url=url):
                self.assertEqual(self.guard(url), reason)


class NameMapTests(unittest.TestCase):
    def test_lists_people_with_other_names_under_their_display_name(self):
        store = FakeStore({MEOW: ["柔喵, 阿喵"], NUONUO: ["我們之間沒有愛"]})
        lines = mn.name_map_lines(9, [NUONUO, MEOW, SUPER], NAMES, profile_store=store)
        self.assertEqual(lines[0], mn.NAME_MAP_HEADER)
        self.assertEqual(lines[1:], [
            "- 糯糯 弗糯糯#1234 也叫：一野shout死你、我們之間沒有愛",
            "- ❤️柔柔喵❤️-時渺#4635 也叫：柔喵、阿喵",
        ], "super 沒有別的叫法，不列")

    def test_discord_names_still_listed_when_profiles_fail(self):
        lines = mn.name_map_lines(9, [NUONUO], NAMES, profile_store=FakeStore(fail=True))
        self.assertEqual(lines[1:], ["- 糯糯 弗糯糯#1234 也叫：一野shout死你"])

    def test_nobody_with_other_names_means_no_section(self):
        self.assertEqual(mn.name_map_lines(9, [SUPER, None], NAMES, profile_store=FakeStore()), [])


class CardLabelTests(unittest.TestCase):
    """人物卡標籤跟聊天行用同一個名字（Discord 顯示名稱）：標籤是自介別名（「柔喵, 阿喵#4635」）時，模型對不到聊天行裡
    用顯示名稱的那個人；沒有 Discord 名字時才用自介別名。"""

    @staticmethod
    def cards(display_names=None, hints=()):
        from llm.persona.persona_card_builder import build_persona_cards
        intro = {"metadata": {"profile_kind": "intro_profile", "author_id": MEOW, "alias": "柔喵, 阿喵"},
                 "source": "vector", "text": "[Intro Profile]\nalias: 柔喵, 阿喵\nbio: 喜歡鳴潮"}
        return build_persona_cards(docs=[intro], requester_user_id=None, participant_user_ids=[],
                                   intent="general", alias_hints=list(hints), max_cards=3,
                                   display_names=display_names)

    def test_display_name_is_the_label(self):
        self.assertEqual(self.cards({MEOW: "❤️柔柔喵❤️-時渺"})[0]["alias"], "❤️柔柔喵❤️-時渺")
        self.assertEqual(self.cards()[0]["alias"], "柔喵, 阿喵", "沒有 Discord 名字時用自介別名")

    def test_asking_by_intro_nickname_still_ranks_the_card(self):
        """標籤換成顯示名稱後，問「阿喵」的加分不能掉。"""
        with_hint = self.cards({MEOW: "❤️柔柔喵❤️-時渺"}, hints=["阿喵"])[0]["score"]
        without = self.cards({MEOW: "❤️柔柔喵❤️-時渺"})[0]["score"]
        self.assertEqual(with_hint - without, 20)


class _RecordingCursor:
    def __init__(self, log):
        self.log = log

    def execute(self, sql, params=None):
        self.log.append((sql, params))

    def fetchall(self):
        return []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class RetrievalLookupTests(unittest.TestCase):
    """/askai 與插話撈人物卡：問句講「一野」時，糯糯的卡要被撈出來。"""

    def test_discord_name_match_joins_the_alias_query(self):
        from llm.retrievers import context_retriever as cr
        if cr.psycopg2 is None:
            self.skipTest("需要 psycopg2")
        log = []

        @contextlib.contextmanager
        def connect():
            yield SimpleNamespace(cursor=lambda: _RecordingCursor(log))

        settings = SimpleNamespace(get_source=lambda name: SimpleNamespace(table_name="member_profiles"),
                                   physical_table=lambda table: f"data_{table}", hybrid_candidate_pool=10)
        with mock.patch.object(cr, "HYBRID_RETRIEVAL_SETTINGS", settings), \
             mock.patch.object(cr, "_pgvector_connect", connect), \
             mock.patch.object(cr, "_get_or_build_vector_index", lambda *a: None):
            cr.retrieve_rag_context_sync("一野最近在幹嘛", 9, None, [], logging.getLogger("test"), 5,
                                         member_names=NAMES)
        alias_params = [p for sql, p in log if "ILIKE ANY" in sql]
        self.assertTrue(alias_params, "別名那一路要有查")
        self.assertIn([NUONUO], alias_params[0], "Discord 名字對到的人要進找人查詢")


class ExportedNamePartsTests(unittest.TestCase):
    """給 search-mcp 的名字片段：bot 寫、search-mcp 讀；去重排序；沒匯出過回 None。"""

    def setUp(self):
        import tempfile
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.object(mn, "MEMBER_NAME_PARTS_PATH", os.path.join(tmp, "parts.json")))

    def test_written_parts_come_back_deduplicated_and_sorted(self):
        self.assertIsNone(mn.exported_name_parts())
        mn.export_name_parts(["阿丙", "小乙", "阿丙", ""], updated_at="2026-11-26T16:00:00+08:00")
        self.assertEqual(mn.exported_name_parts(), ["小乙", "阿丙"])

    def test_the_bot_exports_every_member_of_every_server(self):
        import asyncio

        import discord_bot
        seen = []

        async def fake_parts(guild, ids):
            seen.append((guild.id, list(ids)))
            return frozenset({f"名{guild.id}"})

        guilds = [SimpleNamespace(id=1, members=[SimpleNamespace(id=11), SimpleNamespace(id=12)]),
                  SimpleNamespace(id=2, members=[SimpleNamespace(id=21)])]
        with mock.patch.object(type(discord_bot.bot), "guilds", new_callable=mock.PropertyMock, return_value=guilds), \
                mock.patch("llm.ambient.ambient_search.name_parts_for", fake_parts):
            asyncio.run(discord_bot._export_member_name_parts())
        self.assertEqual(seen, [(1, [11, 12]), (2, [21])])
        self.assertEqual(mn.exported_name_parts(), ["名1", "名2"])


if __name__ == "__main__":
    unittest.main()
