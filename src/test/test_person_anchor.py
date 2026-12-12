"""prompt 裡認人的錨點「名字#尾碼」（llm/preprocess/person_anchor.py）。

守的底線：
- 沒撞號的人一律 4 碼；撞號的人自動加長到分得開為止，其他人不受影響
- 撞號的人有一人離開後，留下的人不縮回 4 碼（離開者的舊訊息還在聊天歷史裡）
- 聊天行、人物卡、招牌梗用的是同一個錨點——撞號加長時三處一起變，模型才對得上是同一個人；名字也是同一個
  （顯示名稱原樣，符號不清掉），模型照抄哪一處的「名字#尾碼」，送出前都拿得掉
- 送出前拿掉模型照抄的「名字#尾碼」：尾碼（跟組 prompt 同一份算法，撞號加長的照算）與前面緊接的名字都對到
  同一個成員才換；點名的人換成 <@id>，其他人只留名字、前面的 @ 一起拿掉；不是任何人尾碼的編號、尾碼對得到
  但前面不是那個人的名字（記一行截短的 INFO）、尾碼後面還接數字的、同名同尾碼分不開的、網址裡的照原樣留著

執行：
    cd src && python -m unittest test.test_person_anchor -v
"""

import asyncio
import os
import sys
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.preprocess import person_anchor  # noqa: E402

NORMAL = "380711801760907274"
A = "111111111111110001"
B = "222222222222220001"   # 跟 A 末四碼相同、末五碼不同
C = "333333333333310001"   # 跟 A、B 末五碼也相同（…10001 vs …20001 vs …10001）


class AnchorTestBase(unittest.TestCase):
    def setUp(self):
        # 加長過的人不縮回，refresh([]) 清不掉——直接換成空的一份
        self.addCleanup(setattr, person_anchor, "_extended", {})


class AnchorTests(AnchorTestBase):
    def test_default_is_four_digits(self):
        self.assertEqual(person_anchor.label("米拉", NORMAL), "米拉#7274")
        self.assertEqual(person_anchor.label("某人", "12"), "某人", "id 太短就不掛錨點")

    def test_only_colliding_people_get_longer(self):
        person_anchor.refresh([NORMAL, A, B])
        self.assertEqual(person_anchor.suffix(A), "10001")
        self.assertEqual(person_anchor.suffix(B), "20001")
        self.assertEqual(person_anchor.suffix(NORMAL), "7274", "沒撞號的人不受影響")

    def test_longer_until_everyone_is_distinct(self):
        person_anchor.refresh([A, B, C])
        tails = {person_anchor.suffix(x) for x in (A, B, C)}
        self.assertEqual(len(tails), 3)
        self.assertEqual(person_anchor.suffix(A), "110001", "A 與 C 末五碼相同，要加到六碼")

    def test_stays_longer_after_the_other_one_leaves(self):
        """B 離開後 A 不縮回 4 碼：縮回的話，B 還在聊天歷史裡的舊訊息也是 4 碼——兩人又變成同一個錨點。"""
        person_anchor.refresh([A, B])
        person_anchor.refresh([A])
        self.assertEqual((person_anchor.suffix(A), person_anchor.suffix(B)), ("10001", "20001"))


class SameAnchorEverywhereTests(AnchorTestBase):
    """撞號加長後，聊天行、人物卡、招牌梗那行都要一起變——只改一處，模型就對不上是同一個人。"""

    def test_chat_line_card_and_tag_line_agree(self):
        from llm.ambient import ambient_memory
        from llm.preprocess.chat_line import name_with_anchor
        from llm.persona.persona_card_builder import persona_card_label

        person_anchor.refresh([A, B])
        name = "糯糯～(小)"      # 暱稱常帶全形符號與括號：三處都照原樣寫
        author = SimpleNamespace(display_name=name, name="x", id=int(A))
        self.assertEqual(name_with_anchor(author), f"{name}#10001")
        self.assertEqual(persona_card_label({"alias": name, "person_id": A}), f"{name}#10001")
        row = {"author_id": A, "tag": "愛講幹話", "mention_count": "5", "sensitivity": "low",
               "last_seen": datetime.now(timezone.utc).isoformat()}
        store = SimpleNamespace(list_signature_tags=lambda **_kw: [row])
        guild = SimpleNamespace(get_member=lambda uid: author if uid == int(A) else None)
        with mock.patch.object(ambient_memory, "get_member_profile_store", lambda: store):
            lines = asyncio.run(ambient_memory.recall_signature_tags(1, [int(A)], guild))
        self.assertEqual([f"（{name}#10001 的招牌梗）愛講幹話"], lines)


JIA = "380711801760901234"       # 甲#1234
YI = "380711801760905678"        # 乙#5678
BING = "380711801760903333"      # 丙#3333：這一輪沒講話，名單裡有
OTHER_JIA = "380711801760904321"  # 另一個也叫「甲」的人，尾碼不同
ME = "380711801760909999"        # bot 自己：伺服器裡叫琇紫，帳號名 Violette
DOG = "380711801760902468"       # 同一個人有「大狗」「狗」兩個名字
ROSTER = {JIA: ["甲"], YI: ["乙"], BING: ["丙"], OTHER_JIA: ["甲"], ME: ["琇紫", "Violette"], DOG: ["狗", "大狗"]}


class StripAnchorsTests(AnchorTestBase):
    """模型照抄 prompt 裡的錨點時，送出前只留名字；認人跟組 prompt 用同一份尾碼，同名、撞到尾碼的都不混淆。"""

    def setUp(self):
        super().setUp()
        person_anchor._extended = {}     # 別的測試 refresh 過的撞號名單不帶進來：沒 refresh 的 A、B 都是 4 碼

    def strip(self, text, *, mention_ids=(), roster=ROSTER):
        return person_anchor.strip_anchors(text, roster, mention_ids=mention_ids)

    def test_a_known_anchor_keeps_only_the_name(self):
        self.assertEqual("甲 說好", self.strip("甲#1234 說好"))

    def test_the_bots_own_anchor_is_stripped_too(self):
        # 群友 @ 它的那句寫成「@Violette#9999」，模型照抄進回覆
        self.assertEqual("Violette 你叫我？琇紫在這", self.strip("@Violette#9999 你叫我？琇紫#9999在這"))

    def test_a_member_who_did_not_speak_this_round_is_recognized(self):
        self.assertEqual("丙 昨天說過", self.strip("丙#3333 昨天說過"))

    def test_a_number_that_is_nobodys_suffix_stays_without_a_log(self):
        with self.assertNoLogs(person_anchor.logger, level="INFO"):
            self.assertEqual("工單 #1111 修好了", self.strip("工單 #1111 修好了"))

    def test_someones_suffix_after_another_word_stays_and_is_logged_short(self):
        text = "前面很長的一段不該整段記進紀錄裡" * 3 + "，工單#1234 修好了"
        with self.assertLogs(person_anchor.logger, level="INFO") as logs:
            self.assertEqual(text, self.strip(text))
        self.assertEqual(1, len(logs.records))
        line = logs.output[0]
        self.assertIn("工單#1234", line)
        self.assertNotIn("前面很長", line, "只記錨點前面幾個字")
        self.assertNotIn(JIA, line, "不記那個人的 id")

    def test_the_name_must_be_right_before_the_hash(self):
        # 他的名字在同一句更前面、或跟「#」隔了空白，都不算他的錨點
        for text in ("甲說工單#1234 修好了", "甲 #1234 修好了"):
            with self.subTest(text=text), self.assertLogs(person_anchor.logger, level="INFO"):
                self.assertEqual(text, self.strip(text))

    def test_more_digits_after_the_suffix_is_not_an_anchor(self):
        self.assertEqual("甲#12345、甲#1234５", self.strip("甲#12345、甲#1234５"))

    def test_a_fullwidth_hash_counts(self):
        self.assertEqual("甲 說好", self.strip("甲＃1234 說好"))

    def test_an_at_before_the_name_goes_with_it(self):
        for text in ("@甲#1234 說好", "@ 甲#1234 說好", "＠甲#1234 說好"):
            with self.subTest(text=text):
                self.assertEqual("甲 說好", self.strip(text))

    def test_mentioned_people_become_real_mentions(self):
        self.assertEqual(f"<@{YI}> 說吃滷肉飯；甲 沒說；<@{YI}> 再說一次",
                         self.strip("@ 乙#5678 說吃滷肉飯；甲#1234 沒說；乙#5678 再說一次", mention_ids=[YI]))

    def test_two_people_with_the_same_name_are_told_apart_by_suffix(self):
        self.assertEqual(f"甲 跟 <@{OTHER_JIA}>", self.strip("甲#1234 跟 甲#4321", mention_ids=[OTHER_JIA]))
        self.assertEqual(f"<@{JIA}> 跟 甲", self.strip("甲#1234 跟 甲#4321", mention_ids=[JIA]))

    def test_colliding_people_are_recognized_only_by_the_longer_suffix(self):
        person_anchor.refresh([A, B])
        roster = {A: ["糯糯"], B: ["米拉"]}
        self.assertEqual(f"<@{A}> 跟 米拉", self.strip("糯糯#10001 跟 米拉#20001", mention_ids=[A], roster=roster))
        self.assertEqual("糯糯#0001 跟 米拉#0001", self.strip("糯糯#0001 跟 米拉#0001", mention_ids=[A], roster=roster),
                         "只寫 4 碼的對不到任何人")

    def test_the_longest_name_wins(self):
        self.assertEqual("大狗 來了", self.strip("@大狗#2468 來了"), "比到「狗」就停的話 @ 會留下來")
        # 兩個人尾碼相同（名單沒 refresh 過）：前面寫的是誰的全名就是誰
        same_tail = {A: ["大狗"], B: ["狗"]}
        self.assertEqual(f"<@{A}> 來了", self.strip("大狗#0001 來了", mention_ids=[A], roster=same_tail))
        self.assertEqual("大狗 來了", self.strip("大狗#0001 來了", mention_ids=[B], roster=same_tail))

    def test_same_name_and_same_suffix_is_left_alone(self):
        with self.assertLogs(person_anchor.logger, level="INFO"):
            self.assertEqual("甲#0001 說好", self.strip("甲#0001 說好", mention_ids=[A], roster={A: ["甲"], B: ["甲"]}))

    def test_several_anchors_in_one_reply(self):
        self.assertEqual("甲、乙、Violette 都在，工單 #1111 也在",
                         self.strip("甲#1234、@乙#5678、Violette#9999 都在，工單 #1111 也在"))

    def test_a_link_whose_fragment_looks_like_an_anchor_is_left_whole(self):
        text = "看 https://example.com/甲#1234 這篇，甲#1234 也說好"
        with self.assertNoLogs(person_anchor.logger, level="INFO"):
            self.assertEqual("看 https://example.com/甲#1234 這篇，甲 也說好", self.strip(text))

    def test_has_anchor_needs_four_digits(self):
        self.assertTrue(person_anchor.has_anchor("甲#1234"))
        self.assertTrue(person_anchor.has_anchor("甲＃1234"))
        self.assertFalse(person_anchor.has_anchor("#12 接這則"))
        self.assertFalse(person_anchor.has_anchor(""))


if __name__ == "__main__":
    unittest.main()
