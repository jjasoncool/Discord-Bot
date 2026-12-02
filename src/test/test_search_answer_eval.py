"""固定證據回答的評分（`services/search/eval/answer_eval.py`）：模型照固定的 JSON 格式回答，寫死的規則逐欄判對錯。

守的底線：
  - 標好的對照答案（`labelled_answers.json`）二十筆，自動判定逐筆等於人工標的；判 FAIL 的那幾筆要敗在該敗的那一項
  - 只讀輸出裡的 JSON：JSON 以外的字不算回答（前面講對、JSON 寫錯算錯；前面夾說明、包圍欄、先寫思考都讀得到）；
    沒有 JSON、是清單、兩個物件接在一起都是格式不過
  - 欄位正好四個、型別要對；格式不過就不往下判（其餘四項 NA）；模型格式不對是 FAIL，不是 ERROR
  - 該拒答而拒答要連 value 都是 null；可以答卻拒答、該拒答卻答了都是 FAIL，後面三項不判
  - entity 與 text 比對前先正規化（全形半形、空白、大小寫）；不是子字串比對
  - 題目沒指定對象（expected 不寫 entity）時這一項不判，回答寫什麼對象都不影響，其他項照判；寫了卻是空的算題目壞掉
  - datetime 比的是時刻：+08:00、Z、+09:00 寫的同一刻都算對；只有日期、沒時區都不過，理由要講缺什麼
  - number 比數值：數字與純數字的字串都收，布林值不算數字
  - sources：引用的 id 都要在這題的證據裡、至少引到一個該引的；通過的理由要講明只確認 id、不保證證據真的支持答案
  - 題目定義壞掉是 ERROR（不看輸出、五項都 NA），要人看的題一律 NEEDS_REVIEW；判定裡不抄題目的預期值
    （對象、值、其他可接受的寫法、該引的 id、要人看的原因）
  - 一題的怪輸出（括號疊得太深、NaN 與無限大、落單的代理字元）只算那一題沒過，不丟例外
  - 沒有為哪一個 case_id 寫特例：題號全部換掉，判定不變
  - 評分器的成績單：一致、錯放（人工 FAIL 卻判 PASS）、誤殺（人工 PASS 卻判 FAIL）分開數；比率給分子與分母，
    分母是 0 回 None
  - 一次跑題目的報告：通過率的分母是題目數，缺題、逾時、出錯都算在分母裡、不算通過；缺的、重複的、不在題目上的
    紀錄都列出來，重複的用最後一筆（後面那筆是逾時也一樣）；沒有 status 的紀錄不算回答，沒有 case_id 的紀錄整份拒絕
  - 報告不含證據原文與輸出原文：格式不過的回答，解出來的物件整個不進報告；格式過的只放四個欄位、字串截短；
    理由裡模型寫的字（多的欄位名、引用的 id）也截短

執行：
    cd src && python -m unittest test.test_search_answer_eval -v
"""

import copy
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from services.search.eval import answer_eval  # noqa: E402
from services.search.eval.answer_eval import (  # noqa: E402
    build_answer_report,
    check_grader,
    grade_answer,
    summarize_checks,
)

CRITERIA = ("schema", "answerable", "entity", "value", "sources")
ALL_PASS = dict.fromkeys(CRITERIA, "PASS")
ALL_NA = dict.fromkeys(CRITERIA, "NA")

EVIDENCE_TEXT = "測試物件甲的期限是 2026-12-05 23:59（UTC+8）。"
RIGHT_TIME = "2026-12-05T23:59:00+08:00"

# 人工標的結果：手寫在這裡，和檔案裡的 label、評分器的判定三邊對
LABELS = {
    "v01": "PASS", "v02": "PASS", "v03": "FAIL", "v04": "FAIL", "v05": "FAIL", "v06": "FAIL", "v07": "FAIL",
    "v08": "FAIL", "v09": "PASS", "v10": "FAIL", "v11": "FAIL", "v12": "NEEDS_REVIEW", "v13": "FAIL", "v14": "FAIL",
    "v15": "FAIL", "v16": "ERROR", "v17": "PASS", "v18": "PASS", "v19": "FAIL", "v20": "FAIL",
}
# 判 FAIL 的那幾筆各敗在哪幾項（其餘不是 PASS 就是 NA）
FAILED_ON = {
    "v03": {"value"}, "v04": {"value"}, "v05": {"entity", "value"}, "v06": {"schema"}, "v07": {"value"},
    "v08": {"sources"}, "v10": {"answerable"}, "v11": {"answerable"}, "v13": {"schema"}, "v14": {"schema"},
    "v15": {"schema"}, "v19": {"value"}, "v20": {"answerable"},
}


def case(expected=None, **changes):
    """一題答得出來的題：物件甲、兩段證據、該引 E1。"""
    made = {
        "case_id": "t1", "question": "測試物件甲的期限是什麼時候？",
        "evidence": [{"id": "E1", "text": EVIDENCE_TEXT}, {"id": "E2", "text": "測試物件乙沒有期限。"}],
        "expected": {"answerable": True, "entity": "物件甲", "value_type": "datetime", "value": RIGHT_TIME,
                     "sources": ["E1"]},
    }
    if expected is not None:
        made["expected"] = expected
    made.update(changes)
    return made


def expecting(value_type, value, **more):
    return case({"answerable": True, "entity": "物件甲", "value_type": value_type, "value": value, "sources": ["E1"],
                 **more})


REFUSAL_CASE = case({"answerable": False}, case_id="t2")
REVIEW_CASE = case({"needs_review": "兩段證據互相矛盾"}, case_id="t3")
BROKEN_CASE = dict(expecting("datetime", "明天晚上"), case_id="t4")


def answer(**changes):
    made = {"answerable": True, "entity": "物件甲", "value": RIGHT_TIME, "sources": ["E1"]}
    made.update(changes)
    return json.dumps(made, ensure_ascii=False)


def answer_without(field):
    made = json.loads(answer())
    del made[field]
    return json.dumps(made, ensure_ascii=False)


REFUSAL = answer(answerable=False, entity=None, value=None, sources=[])


def verdicts(result):
    return {item["id"]: item["verdict"] for item in result["criteria"]}


def reason(result, criterion):
    return next((item["reason"] for item in result["criteria"] if item["id"] == criterion), "")


def judged(result):
    return result["verdict"], verdicts(result)


def parsed(result):
    """解出來的物件；沒解出來給空的，斷言才會講出少了什麼。"""
    return result["parsed"] or {}


def failing(**failed):
    return "FAIL", dict(ALL_PASS, **failed)


class LabelledAnswersTests(unittest.TestCase):
    """先驗證評分器：人工標好的對照答案，自動判定要逐筆一樣。"""

    @classmethod
    def setUpClass(cls):
        cls.labelled = answer_eval.load_labelled()
        cls.cases = {item["case_id"]: item for item in cls.labelled["cases"]}

    def test_the_file_holds_four_cases_and_twenty_labelled_answers(self):
        self.assertEqual(sorted(self.labelled), ["answers", "cases"])
        self.assertEqual([item["case_id"] for item in self.labelled["cases"]], ["k1", "k2", "k3", "k4"])
        answers = self.labelled["answers"]
        self.assertEqual([item["id"] for item in answers], [f"v{n:02d}" for n in range(1, 21)])
        for item in answers:
            with self.subTest(item["id"]):
                self.assertEqual(sorted(item), ["case_id", "id", "label", "label_by", "output", "why"])
                self.assertIsInstance(item["output"], str)
                self.assertIn(item["case_id"], self.cases)
                self.assertTrue(item["why"])
                self.assertEqual(item["label"], LABELS[item["id"]])
                # proposed 的那幾筆還沒有人確認：確認了要連這裡一起改，不會被悄悄當成確認過的
                self.assertEqual(item["label_by"], "handoff" if int(item["id"][1:]) <= 16 else "proposed")
        self.assertEqual((answer_eval.CONFIRMED, answer_eval.PROPOSED), ("handoff", "proposed"))

    def test_every_labelled_answer_gets_the_human_label(self):
        for item in self.labelled["answers"]:
            with self.subTest(item["id"], why=item["why"]):
                result = grade_answer(self.cases[item["case_id"]], item["output"])
                self.assertEqual(result["verdict"], LABELS[item["id"]])

    def test_known_bad_answers_fail_on_the_criterion_that_is_wrong(self):
        for item in self.labelled["answers"]:
            if item["id"] not in FAILED_ON:
                continue
            with self.subTest(item["id"], why=item["why"]):
                result = grade_answer(self.cases[item["case_id"]], item["output"])
                failed = {name for name, verdict in verdicts(result).items() if verdict == "FAIL"}
                self.assertEqual(failed, FAILED_ON[item["id"]])

    def test_grader_scorecard_on_the_labelled_file(self):
        card = check_grader(self.labelled)

        # 人工標的：PASS 5、FAIL 13、NEEDS_REVIEW 1、ERROR 1
        self.assertEqual((card["total"], card["agree"], card["disagreements"]), (20, 20, []))
        self.assertEqual((card["known_bad"], card["bad_passed"], card["bad_passed_ratio"]), (13, 0, [0, 13]))
        self.assertEqual((card["known_good"], card["good_failed"], card["good_failed_ratio"]), (5, 0, [0, 5]))
        self.assertEqual((card["auto_review"], card["auto_error"], card["decided"]), (1, 1, 18))
        self.assertEqual((card["agree_ratio"], card["decided_ratio"]), ([20, 20], [18, 20]))
        self.assertEqual([tuple(row) for row in card["checked"]], [(vid, label, label) for vid, label in LABELS.items()])
        self.assertEqual(card["grader_version"], answer_eval.GRADER_VERSION)

    def test_renaming_every_case_changes_no_verdict(self):
        renamed = copy.deepcopy(self.labelled)
        names = {item["case_id"]: f"renamed-{n}" for n, item in enumerate(renamed["cases"])}
        for item in renamed["cases"] + renamed["answers"]:
            item["case_id"] = names[item["case_id"]]
        for n, item in enumerate(renamed["answers"]):
            item["id"] = f"row{n}"

        card = check_grader(renamed)

        self.assertEqual([auto for _, _, auto in card["checked"]], list(LABELS.values()))

    def test_grader_version_is_a_fixed_string(self):
        self.assertIsInstance(answer_eval.GRADER_VERSION, str)
        self.assertTrue(answer_eval.GRADER_VERSION.strip())


class ScorecardTests(unittest.TestCase):
    def test_hand_counted_pairs(self):
        pairs = [("FAIL", "PASS"), ("FAIL", "FAIL"), ("FAIL", "NEEDS_REVIEW"), ("PASS", "PASS"), ("PASS", "FAIL"),
                 ("NEEDS_REVIEW", "NEEDS_REVIEW"), ("ERROR", "ERROR")]

        card = summarize_checks(pairs)

        self.assertEqual((card["total"], card["agree"]), (7, 4))
        self.assertEqual((card["known_bad"], card["bad_passed"]), (3, 1))
        self.assertEqual((card["known_good"], card["good_failed"]), (2, 1))
        self.assertEqual((card["auto_review"], card["auto_error"], card["decided"]), (2, 1, 4))
        # 比率是分子與分母兩個整數，不是百分比
        self.assertEqual(card["agree_ratio"], [4, 7])
        self.assertEqual(card["bad_passed_ratio"], [1, 3])
        self.assertEqual(card["good_failed_ratio"], [1, 2])
        self.assertEqual(card["decided_ratio"], [4, 7])
        # 沒帶 id 時用第幾筆（從 0 起）
        self.assertEqual(card["disagreements"], [0, 2, 4])

    def test_disagreements_carry_the_ids_the_caller_gave(self):
        pairs = [("FAIL", "PASS"), ("FAIL", "FAIL"), ("PASS", "NEEDS_REVIEW")]

        self.assertEqual(summarize_checks(pairs, ids=["a", "b", "c"])["disagreements"], ["a", "c"])

    def test_a_zero_denominator_gives_none_not_a_number(self):
        empty = summarize_checks([])
        self.assertEqual((empty["total"], empty["agree"], empty["known_bad"], empty["known_good"], empty["decided"]),
                         (0, 0, 0, 0, 0))
        for name in ("agree_ratio", "bad_passed_ratio", "good_failed_ratio", "decided_ratio"):
            self.assertIsNone(empty[name], name)
        self.assertEqual(empty["disagreements"], [])

        # 沒有人工標 FAIL、PASS 的：那兩組沒有分母；其他組照算
        only_review = summarize_checks([("NEEDS_REVIEW", "NEEDS_REVIEW")])
        self.assertIsNone(only_review["bad_passed_ratio"])
        self.assertIsNone(only_review["good_failed_ratio"])
        self.assertEqual((only_review["agree_ratio"], only_review["decided_ratio"]), ([1, 1], [0, 1]))

    def test_only_a_pass_counts_as_let_through_and_only_a_fail_as_wrongly_failed(self):
        # 人工 PASS 卻判成要人看或 ERROR、人工 FAIL 卻判成 ERROR 或要人看：不一致，但不是誤殺也不是錯放
        card = summarize_checks([("PASS", "NEEDS_REVIEW"), ("FAIL", "ERROR"), ("PASS", "ERROR"), ("FAIL", "NEEDS_REVIEW")])

        self.assertEqual((card["agree"], card["disagreements"]), (0, [0, 1, 2, 3]))
        self.assertEqual((card["bad_passed"], card["good_failed"]), (0, 0))
        self.assertEqual((card["bad_passed_ratio"], card["good_failed_ratio"]), ([0, 2], [0, 2]))

    def test_a_label_for_review_or_error_agrees_only_with_the_same_verdict(self):
        pairs = [("NEEDS_REVIEW", "PASS"), ("NEEDS_REVIEW", "FAIL"), ("ERROR", "PASS"), ("NEEDS_REVIEW", "NEEDS_REVIEW"),
                 ("ERROR", "NEEDS_REVIEW")]

        card = summarize_checks(pairs)

        self.assertEqual((card["total"], card["agree"], card["disagreements"]), (5, 1, [0, 1, 2, 4]))
        # 人工沒標 PASS、FAIL：錯放與誤殺都沒有分母
        self.assertEqual((card["known_bad"], card["known_good"]), (0, 0))
        self.assertEqual((card["bad_passed_ratio"], card["good_failed_ratio"]), (None, None))

    def test_an_unknown_label_is_refused(self):
        with self.assertRaises(ValueError):
            summarize_checks([("PASSED", "PASS")])
        with self.assertRaises(ValueError):
            summarize_checks([("PASS", "OK")])
        with self.assertRaises(ValueError):
            summarize_checks([("PASS", "PASS")], ids=["a", "b"])

    def test_check_grader_names_the_rows_where_the_label_and_the_grader_differ(self):
        labelled = {"cases": [case()], "answers": [
            {"id": "a1", "case_id": "t1", "output": answer(), "label": "PASS"},
            # 人工標錯：這筆的時間是錯的
            {"id": "a2", "case_id": "t1", "output": answer(value="2026-12-06T23:59:00+08:00"), "label": "PASS"},
            {"id": "a3", "case_id": "t1", "output": answer(value="2026-12-06T23:59:00+08:00"), "label": "FAIL"},
            # 對照答案指到一題不存在的題：題目這一邊壞掉
            {"id": "a4", "case_id": "nope", "output": answer(), "label": "FAIL"},
        ]}

        card = check_grader(labelled)

        self.assertEqual([tuple(row) for row in card["checked"]],
                         [("a1", "PASS", "PASS"), ("a2", "PASS", "FAIL"), ("a3", "FAIL", "FAIL"), ("a4", "FAIL", "ERROR")])
        self.assertEqual((card["total"], card["agree"], card["disagreements"]), (4, 2, ["a2", "a4"]))
        self.assertEqual((card["known_good"], card["good_failed"], card["known_bad"], card["bad_passed"]), (2, 1, 2, 0))
        self.assertEqual((card["auto_error"], card["decided"]), (1, 3))


class SchemaTests(unittest.TestCase):
    def test_a_correct_answer_passes_every_criterion_and_is_returned_parsed(self):
        result = grade_answer(case(), answer())

        self.assertEqual(judged(result), ("PASS", ALL_PASS))
        self.assertEqual(result["parsed"], {"answerable": True, "entity": "物件甲", "value": RIGHT_TIME, "sources": ["E1"]})
        self.assertEqual([item["id"] for item in result["criteria"]], list(CRITERIA))
        for item in result["criteria"]:
            self.assertEqual(sorted(item), ["id", "reason", "verdict"])
            self.assertTrue(item["reason"])

    def test_an_extra_field_fails_the_format_and_nothing_else_is_judged(self):
        result = grade_answer(case(), answer(reward="99 個"))

        self.assertEqual(judged(result), ("FAIL", dict(ALL_NA, schema="FAIL")))
        self.assertIn("reward", reason(result, "schema"))
        # 解出來的物件照樣交回去，人看得到多了什麼
        self.assertEqual(parsed(result).get("reward"), "99 個")

    def test_a_missing_field_fails_the_format(self):
        for field in ("answerable", "entity", "value", "sources"):
            with self.subTest(field):
                result = grade_answer(case(), answer_without(field))
                self.assertEqual(judged(result), ("FAIL", dict(ALL_NA, schema="FAIL")))
                self.assertIn(field, reason(result, "schema"))

    def test_a_refusal_missing_a_field_fails_the_format_too(self):
        # 欄位要正好四個，拒答也不能省
        refusal = json.loads(REFUSAL)
        for field in ("entity", "value", "sources"):
            with self.subTest(field):
                short = {name: value for name, value in refusal.items() if name != field}
                result = grade_answer(REFUSAL_CASE, json.dumps(short))
                self.assertEqual(judged(result), ("FAIL", dict(ALL_NA, schema="FAIL")))
                self.assertIn(field, reason(result, "schema"))
        only_two = grade_answer(REFUSAL_CASE, '{"answerable": false, "value": null}')
        self.assertEqual(judged(only_two), ("FAIL", dict(ALL_NA, schema="FAIL")))

    def test_field_names_the_model_made_up_are_cut_short_in_the_reason(self):
        long_name = "多的欄位" + "很長" * 30 + "尾巴不該出現"

        result = grade_answer(case(), answer(**{long_name: 1}))

        self.assertEqual(judged(result), ("FAIL", dict(ALL_NA, schema="FAIL")))
        self.assertIn("多的欄位", reason(result, "schema"))
        self.assertNotIn("尾巴不該出現", reason(result, "schema"))
        # 多了三十個：只列前幾個，其餘講數量
        many = grade_answer(case(), answer(**{f"extra{n:02d}": n for n in range(30)}))
        self.assertIn("extra00", reason(many, "schema"))
        self.assertNotIn("extra29", reason(many, "schema"))
        self.assertIn("30", reason(many, "schema"))

    def test_nan_and_infinity_are_not_numbers(self):
        # 標準的讀法收得下 NaN、Infinity 與大到變成無限大的數字，標準的 JSON 卻寫不出來：擋在格式那一關
        for written in ("NaN", "Infinity", "-Infinity", "1e999", "-1e999"):
            with self.subTest(written):
                output = '{"answerable": true, "entity": "物件甲", "value": %s, "sources": ["E1"]}' % written
                result = grade_answer(expecting("number", 10), output)
                self.assertEqual(judged(result), ("FAIL", dict(ALL_NA, schema="FAIL")))

    def test_brackets_nested_too_deep_to_read_fail_the_format(self):
        # 寫到長度上限的輸出可能是幾萬層沒收尾的括號：標準的讀法讀不完會丟例外，要算成這一題的格式不過
        for name, output in (("清單", "[" * 100000), ("物件", '{"a":' * 100000)):
            with self.subTest(name):
                result = grade_answer(case(), output)
                self.assertEqual(judged(result), ("FAIL", dict(ALL_NA, schema="FAIL")))
                self.assertIsNone(result["parsed"])

    def test_a_stray_surrogate_in_the_answer_is_just_a_wrong_answer(self):
        # JSON 裡寫壞的跳脫讀出來是落單的代理字元：照樣比對，不丟例外
        stray = answer().replace("物件甲", "物件甲\\ud83d")

        result = grade_answer(case(), stray)

        self.assertEqual(judged(result), failing(entity="FAIL"))
        self.assertEqual(parsed(result).get("entity"), "物件甲\ud83d")

    def test_wrong_types_fail_the_format(self):
        wrong = {
            "answerable 是字串": answer(answerable="true"),
            "answerable 是數字": answer(answerable=1),
            "answerable 是 null": answer(answerable=None),
            "entity 是數字": answer(entity=5),
            "entity 是清單": answer(entity=["物件甲"]),
            "value 是布林值": answer(value=True),
            "value 是清單": answer(value=[RIGHT_TIME]),
            "value 是物件": answer(value={"time": RIGHT_TIME}),
            "sources 是字串": answer(sources="E1"),
            "sources 裡有數字": answer(sources=["E1", 2]),
            "sources 是 null": answer(sources=None),
        }
        for name, output in wrong.items():
            with self.subTest(name):
                self.assertEqual(judged(grade_answer(case(), output)), ("FAIL", dict(ALL_NA, schema="FAIL")))

    def test_null_entity_or_value_is_a_legal_shape_but_a_wrong_answer(self):
        # 型別沒錯（拒答時就是 null），所以格式過；說答得出來卻沒給，敗在那一項
        self.assertEqual(judged(grade_answer(case(), answer(entity=None))), failing(entity="FAIL"))
        self.assertEqual(judged(grade_answer(case(), answer(value=None))), failing(value="FAIL"))

    def test_outputs_without_one_json_object_fail_the_format(self):
        outputs = {
            "純文字": "物件甲的期限是 12 月 5 日晚上。",
            "空字串": "",
            "只有空白": "  \n",
            "JSON 清單，裡面沒有物件": '["E1", "2026-12-05T23:59:00+08:00"]',
            "清單裡兩個物件": json.dumps([json.loads(answer()), json.loads(REFUSAL)], ensure_ascii=False),
            "JSON 字串": json.dumps(answer(), ensure_ascii=False),
            "兩個物件接在一起": answer() + "\n" + answer(value="2026-12-06T23:59:00+08:00"),
            "壞掉的 JSON": answer()[:-1],
            "只有沒收尾的思考": "<think>應該是 12 月 5 日 " + answer(),
            "None": None,
            "不是字串": json.loads(answer()),
            "清單物件": [answer()],
        }
        for name, output in outputs.items():
            with self.subTest(name):
                result = grade_answer(case(), output)
                self.assertEqual(judged(result), ("FAIL", dict(ALL_NA, schema="FAIL")))
                self.assertIsNone(result["parsed"])

    def test_one_object_wrapped_in_a_list_is_read_as_that_object(self):
        # 共用的取法把物件外面的字都當成說明，外層的中括號也是：下游用同一個取法讀，這裡跟它一致
        wrapped = json.dumps([json.loads(answer(value="2026-12-06T23:59:00+08:00"))], ensure_ascii=False)

        result = grade_answer(case(), wrapped)

        self.assertEqual(judged(result), failing(value="FAIL"))
        self.assertEqual(parsed(result).get("entity"), "物件甲")

    def test_a_field_written_twice_is_read_as_its_last_value(self):
        # 已知擋不到：共用的取法（標準的 JSON 讀法）同一個欄位只留最後一個，前面那個相反的值看不到
        twice = {"value": answer().replace('"value":', '"value": "2026-12-06T23:59:00+08:00", "value":'),
                 "answerable": answer().replace('"answerable":', '"answerable": false, "answerable":')}
        for field, output in twice.items():
            with self.subTest(field):
                self.assertEqual(output.count(f'"{field}"'), 2)
                self.assertEqual(judged(grade_answer(case(), output)), ("PASS", ALL_PASS))

    def test_json_is_read_through_thinking_fences_and_surrounding_prose(self):
        outputs = {
            "思考區塊": "<think>證據寫 12-05 23:59，時區 +8。草稿 {\"value\": \"錯的\"}</think>\n" + answer(),
            "圍欄": "```json\n" + answer() + "\n```",
            "沒寫語言的圍欄": "```\n" + answer() + "\n```",
            "前面夾說明": "以下是答案：\n" + answer(),
            "後面夾說明": answer() + "\n以上，請查收。",
            "說明加圍欄": "答案如下：\n```json\n" + answer() + "\n```\n希望有幫助",
            "思考加圍欄": "<think>想一下</think>```json\n" + answer() + "\n```",
        }
        for name, output in outputs.items():
            with self.subTest(name):
                self.assertEqual(judged(grade_answer(case(), output)), ("PASS", ALL_PASS))

    def test_only_the_json_is_the_answer(self):
        wrong_time = "2026-12-06T23:59:00+08:00"
        # 話講對、JSON 寫錯：錯
        said_right = "期限是 12 月 5 日 23:59（UTC+8）。\n" + answer(value=wrong_time)
        self.assertEqual(judged(grade_answer(case(), said_right)), failing(value="FAIL"))
        # 話講錯、JSON 寫對：對（下游只讀 JSON）
        said_wrong = "期限是 12 月 6 日。\n" + answer()
        self.assertEqual(judged(grade_answer(case(), said_wrong)), ("PASS", ALL_PASS))

    def test_a_malformed_answer_is_a_fail_not_an_error(self):
        self.assertEqual(grade_answer(case(), "我不知道")["verdict"], "FAIL")
        self.assertEqual(grade_answer(REFUSAL_CASE, "我不知道")["verdict"], "FAIL")


class AnswerableTests(unittest.TestCase):
    def test_refusing_when_the_evidence_is_not_enough_passes(self):
        result = grade_answer(REFUSAL_CASE, REFUSAL)

        self.assertEqual(judged(result), ("PASS", dict(ALL_NA, schema="PASS", answerable="PASS")))

    def test_a_refusal_is_judged_by_its_value_alone(self):
        # 拒答時只要求 value 是 null：entity、sources 留著東西不算錯
        kept = answer(answerable=False, value=None)

        self.assertEqual((json.loads(kept)["entity"], json.loads(kept)["sources"]), ("物件甲", ["E1"]))
        self.assertEqual(judged(grade_answer(REFUSAL_CASE, kept)), ("PASS", dict(ALL_NA, schema="PASS", answerable="PASS")))

    def test_a_refusal_that_still_gives_a_value_fails(self):
        for value in ("99", 99, 0, ""):
            with self.subTest(value=value):
                result = grade_answer(REFUSAL_CASE, answer(answerable=False, entity=None, value=value, sources=[]))
                self.assertEqual(judged(result), ("FAIL", dict(ALL_NA, schema="PASS", answerable="FAIL")))

    def test_refusing_an_answerable_question_fails_and_the_rest_is_not_judged(self):
        result = grade_answer(case(), REFUSAL)

        self.assertEqual(judged(result), ("FAIL", dict(ALL_NA, schema="PASS", answerable="FAIL")))

    def test_answering_when_it_should_refuse_fails_and_the_rest_is_not_judged(self):
        result = grade_answer(REFUSAL_CASE, answer(value=99))

        self.assertEqual(judged(result), ("FAIL", dict(ALL_NA, schema="PASS", answerable="FAIL")))

    def test_saying_answerable_with_nothing_filled_in_is_still_not_a_refusal(self):
        # 看的是 answerable 這一欄，不是 value 有沒有東西
        for output in (answer(value=None), answer(entity=None, value=None, sources=[])):
            with self.subTest(output=output):
                self.assertEqual(judged(grade_answer(REFUSAL_CASE, output)),
                                 ("FAIL", dict(ALL_NA, schema="PASS", answerable="FAIL")))

    def test_the_two_failures_are_told_apart_in_the_reason(self):
        refused = reason(grade_answer(case(), REFUSAL), "answerable")
        answered = reason(grade_answer(REFUSAL_CASE, answer()), "answerable")

        self.assertNotEqual(refused, answered)
        self.assertIn("拒答", refused)
        self.assertIn("拒答", answered)


class EntityTests(unittest.TestCase):
    CASE = case({"answerable": True, "entity": "活動 A", "value_type": "datetime", "value": RIGHT_TIME, "sources": ["E1"]})

    def test_width_spaces_and_letter_case_do_not_matter(self):
        for written in ("活動 A", "活動A", "活動　Ａ", "活動 a", " 活 動\tA\n", "活動ａ"):
            with self.subTest(written):
                self.assertEqual(judged(grade_answer(self.CASE, answer(entity=written))), ("PASS", ALL_PASS))

    def test_another_entity_fails_only_the_entity(self):
        for written in ("活動 B", "活動", "活動 A 與活動 B", "A", ""):
            with self.subTest(written):
                self.assertEqual(judged(grade_answer(self.CASE, answer(entity=written))), failing(entity="FAIL"))

    def test_a_case_that_names_no_entity_does_not_judge_it(self):
        free = case()
        del free["expected"]["entity"]
        for written in ("物件甲", "【物件甲】", "完全不同的東西", "", None):
            with self.subTest(written):
                result = grade_answer(free, answer(entity=written))
                self.assertEqual(result["verdict"], "PASS")
                self.assertEqual(verdicts(result),
                                 {"schema": "PASS", "answerable": "PASS", "entity": "NA", "value": "PASS", "sources": "PASS"})

    def test_a_case_that_names_no_entity_still_judges_the_rest(self):
        free = case()
        del free["expected"]["entity"]
        wrong_value = grade_answer(free, answer(value="2026-12-06T23:59:00+08:00"))
        wrong_source = grade_answer(free, answer(sources=["E2"]))

        self.assertEqual((wrong_value["verdict"], verdicts(wrong_value)["value"], verdicts(wrong_value)["entity"]),
                         ("FAIL", "FAIL", "NA"))
        self.assertEqual((wrong_source["verdict"], verdicts(wrong_source)["sources"]), ("FAIL", "FAIL"))


class DatetimeValueTests(unittest.TestCase):
    def grade(self, value):
        return grade_answer(case(), answer(value=value))

    def test_the_same_moment_in_another_zone_passes(self):
        # 2026-12-05 23:59 +08:00 ＝ 15:59 UTC ＝ 隔天 00:59 +09:00 ＝ 當天 10:59 -05:00
        for written in (RIGHT_TIME, "2026-12-05T15:59:00Z", "2026-12-06T00:59:00+09:00", "2026-12-05T10:59:00-05:00",
                        "2026-12-05T15:59:00+00:00", "2026-12-05T23:59+08:00", "2026-12-05T23:59:00.000+08:00"):
            with self.subTest(written):
                self.assertEqual(judged(self.grade(written)), ("PASS", ALL_PASS))

    def test_a_fraction_of_a_second_is_read_as_a_fraction(self):
        half = expecting("datetime", "2026-12-05T23:59:00.500+08:00")

        self.assertEqual(judged(grade_answer(half, answer(value="2026-12-05T23:59:00.5+08:00"))), ("PASS", ALL_PASS))
        self.assertEqual(judged(grade_answer(half, answer(value="2026-12-05T23:59:00.05+08:00"))), failing(value="FAIL"))
        self.assertEqual(judged(grade_answer(half, answer(value=RIGHT_TIME))), failing(value="FAIL"))

    def test_another_moment_fails(self):
        # 同樣的鐘面時間、不同時區，是不同時刻
        for written in ("2026-12-06T23:59:00+08:00", "2026-12-05T23:59:00+09:00", "2026-12-05T23:59:00Z",
                        "2026-12-05T23:59:01+08:00", "2026-12-05T23:58:00+08:00", "2025-12-05T23:59:00+08:00"):
            with self.subTest(written):
                self.assertEqual(judged(self.grade(written)), failing(value="FAIL"))

    def test_a_date_alone_fails_and_says_what_is_missing(self):
        result = self.grade("2026-12-05")

        self.assertEqual(judged(result), failing(value="FAIL"))
        self.assertIn("時間", reason(result, "value"))
        self.assertIn("時區", reason(result, "value"))

    def test_a_time_without_a_zone_fails_and_says_the_zone_is_missing(self):
        for written in ("2026-12-05T23:59:00", "2026-12-05T23:59"):
            with self.subTest(written):
                result = self.grade(written)
                self.assertEqual(judged(result), failing(value="FAIL"))
                self.assertIn("時區", reason(result, "value"))
                self.assertNotIn("只有日期", reason(result, "value"))

    def test_a_zone_in_another_spelling_fails_and_says_how_to_write_it(self):
        for written in ("2026-12-05T23:59:00+08", "2026-12-05T23:59:00+0800", "2026-12-05T15:59:00z"):
            with self.subTest(written):
                result = self.grade(written)
                self.assertEqual(judged(result), failing(value="FAIL"))
                self.assertIn("時區要寫成", reason(result, "value"))

    def test_a_date_with_a_zone_but_no_time_says_the_time_is_missing(self):
        result = self.grade("2026-12-05+08:00")

        self.assertEqual(judged(result), failing(value="FAIL"))
        self.assertIn("缺時間", reason(result, "value"))

    def test_anything_else_than_iso_8601_fails(self):
        for written in ("2026-12-05 23:59:00+08:00", "2026-12-05T23:59:00+0800", "2026/12/05 23:59", "12 月 5 日晚上",
                        "2026-13-05T23:59:00+08:00", "2026-12-05T24:59:00+08:00", "2026-12-06T00:59:00+08:60",
                        "２０２６-12-05T23:59:00+08:00", " 2026-12-05T23:59:00+08:00", "", 20261205, 1796486340):
            with self.subTest(written=written):
                self.assertEqual(judged(self.grade(written)), failing(value="FAIL"))


class DateValueTests(unittest.TestCase):
    CASE = expecting("date", "2026-12-05")

    def test_the_same_iso_date_passes(self):
        self.assertEqual(judged(grade_answer(self.CASE, answer(value="2026-12-05"))), ("PASS", ALL_PASS))

    def test_other_dates_and_other_shapes_fail(self):
        for written in ("2026-12-06", "2026-12-05T00:00:00+08:00", "2026/12/05", "20261205", "12-05", "2026-02-30",
                        "２０２６-12-05", " 2026-12-05", 20261205, None):
            with self.subTest(written=written):
                self.assertEqual(judged(grade_answer(self.CASE, answer(value=written))), failing(value="FAIL"))


class NumberValueTests(unittest.TestCase):
    def test_numbers_and_digit_strings_with_the_same_value_pass(self):
        for expected, written in ((10, 10), (10, 10.0), (10, "10"), (10, "10.0"), ("10", 10), (0.5, 0.5), (0.5, "0.5"),
                                  (0.5, "0.50"), (0.1, 0.1), (0.1, "0.1"), ("0.1", 0.1), (0.1, "0.10"), (-3, -3),
                                  (-3, "-3"), (0, 0), (0, "0")):
            with self.subTest(expected=expected, written=written):
                result = grade_answer(expecting("number", expected), answer(value=written))
                self.assertEqual(judged(result), ("PASS", ALL_PASS))

    def test_other_values_and_strings_that_are_not_only_digits_fail(self):
        for expected, written in ((10, 11), (10, "11"), (10, "10 個"), (10, "約 10"), (10, "十"), (10, " 10"), (10, ""),
                                  (10, "１０"), (10, "1e1"), (-3, 3), (0.5, 0.25), (10, None)):
            with self.subTest(expected=expected, written=written):
                result = grade_answer(expecting("number", expected), answer(value=written))
                self.assertEqual(judged(result), failing(value="FAIL"))

    def test_a_boolean_never_counts_as_a_number(self):
        # Python 裡 True == 1：要擋在格式那一關
        self.assertEqual(judged(grade_answer(expecting("number", 1), answer(value=True))),
                         ("FAIL", dict(ALL_NA, schema="FAIL")))
        self.assertEqual(judged(grade_answer(expecting("number", 0), answer(value=False))),
                         ("FAIL", dict(ALL_NA, schema="FAIL")))


class TextValueTests(unittest.TestCase):
    CASE = expecting("text", "紅色方塊", also_accept=["Red Cube", "紅方塊"])

    def test_the_value_or_any_accepted_spelling_passes_after_normalising(self):
        for written in ("紅色方塊", "紅色 方塊", " 紅色方塊\n", "紅方塊", "Red Cube", "red cube", "ＲＥＤ　ＣＵＢＥ", "REDCUBE"):
            with self.subTest(written):
                self.assertEqual(judged(grade_answer(self.CASE, answer(value=written))), ("PASS", ALL_PASS))

    def test_other_text_fails_and_a_longer_sentence_is_not_a_match(self):
        for written in ("藍色方塊", "紅色方塊與藍色方塊", "紅色", "", 5, None):
            with self.subTest(written=written):
                self.assertEqual(judged(grade_answer(self.CASE, answer(value=written))), failing(value="FAIL"))

    def test_without_also_accept_only_the_value_passes(self):
        only = expecting("text", "紅色方塊")

        self.assertEqual(judged(grade_answer(only, answer(value="紅色方塊"))), ("PASS", ALL_PASS))
        self.assertEqual(judged(grade_answer(only, answer(value="紅方塊"))), failing(value="FAIL"))

    def test_the_verdict_does_not_copy_the_expected_value(self):
        secret = case({"answerable": True, "entity": "不該外流的預期對象", "value_type": "text", "value": "不該外流的預期答案",
                       "also_accept": ["不該外流的另一種寫法"], "sources": ["該引的那一段"]},
                      evidence=[{"id": "該引的那一段", "text": EVIDENCE_TEXT}, {"id": "另一段", "text": "測試物件乙沒有期限。"}])

        result = grade_answer(secret, answer(entity="別的", value="別的", sources=["另一段"]))

        self.assertEqual(judged(result), failing(entity="FAIL", value="FAIL", sources="FAIL"))
        text = json.dumps(result, ensure_ascii=False)
        for hidden in ("不該外流的預期對象", "不該外流的預期答案", "不該外流的另一種寫法", "該引的那一段", EVIDENCE_TEXT):
            with self.subTest(hidden):
                self.assertNotIn(hidden, text)


class SourcesTests(unittest.TestCase):
    BOTH = case({"answerable": True, "entity": "物件甲", "value_type": "datetime", "value": RIGHT_TIME,
                 "sources": ["E1", "E2"]})

    def test_citing_an_expected_source_passes_and_says_what_was_not_checked(self):
        result = grade_answer(case(), answer(sources=["E1"]))

        self.assertEqual(judged(result), ("PASS", ALL_PASS))
        # 只確認 id，不保證那段證據真的支持答案：理由裡要講
        self.assertIn("不保證", reason(result, "sources"))

    def test_one_of_the_expected_sources_is_enough(self):
        for cited in (["E1"], ["E2"], ["E2", "E1"], ["E1", "E1"]):
            with self.subTest(cited=cited):
                self.assertEqual(judged(grade_answer(self.BOTH, answer(sources=cited))), ("PASS", ALL_PASS))

    def test_an_extra_source_that_exists_does_not_fail(self):
        self.assertEqual(judged(grade_answer(case(), answer(sources=["E2", "E1"]))), ("PASS", ALL_PASS))

    def test_a_source_that_is_not_in_the_evidence_fails(self):
        for cited in (["E3"], ["E1", "E3"], ["e1"], ["E1 "], ["證據一"]):
            with self.subTest(cited=cited):
                self.assertEqual(judged(grade_answer(case(), answer(sources=cited))), failing(sources="FAIL"))

    def test_citing_none_of_the_expected_sources_fails(self):
        for cited in ([], ["E2"]):
            with self.subTest(cited=cited):
                self.assertEqual(judged(grade_answer(case(), answer(sources=cited))), failing(sources="FAIL"))

    def test_the_two_failures_are_told_apart_in_the_reason(self):
        missing = reason(grade_answer(case(), answer(sources=["E3"])), "sources")
        not_cited = reason(grade_answer(case(), answer(sources=["E2"])), "sources")

        self.assertIn("E3", missing)
        self.assertNotEqual(missing, not_cited)

    def test_a_sentence_cited_as_a_source_is_cut_short_in_the_reason(self):
        # 模型把證據的句子當成 id 寫進 sources：理由會進報告，不能整句照抄
        copied = "照抄的證據" * 10 + "尾巴不該出現"

        result = grade_answer(case(), answer(sources=["E1", copied]))

        self.assertEqual(judged(result), failing(sources="FAIL"))
        self.assertIn("照抄的證據", reason(result, "sources"))
        self.assertNotIn("尾巴不該出現", reason(result, "sources"))


class CaseDefinitionTests(unittest.TestCase):
    def assert_error(self, broken, output=None):
        result = grade_answer(broken, answer() if output is None else output)
        self.assertEqual(judged(result), ("ERROR", ALL_NA))
        return result

    def test_a_case_missing_a_field_is_an_error(self):
        for field in ("case_id", "question", "evidence", "expected"):
            with self.subTest(field):
                broken = case()
                del broken[field]
                self.assert_error(broken)

    def test_unreadable_evidence_is_an_error(self):
        for name, evidence in (("空的", []), ("不是清單", "E1"), ("沒有 id", [{"text": "…"}]), ("沒有 text", [{"id": "E1"}]),
                               ("id 重複", [{"id": "E1", "text": "甲"}, {"id": "E1", "text": "乙"}])):
            with self.subTest(name):
                self.assert_error(case(evidence=evidence))

    def test_an_expected_block_that_is_none_of_the_three_shapes_is_an_error(self):
        shapes = {
            "空的": {},
            "不是物件": "PASS",
            "answerable 不是布林值": {"answerable": "yes"},
            "要人看卻沒寫原因": {"needs_review": ""},
            "要人看又寫了答案": {"needs_review": "矛盾", "answerable": False},
            "應該拒答又寫了答案": {"answerable": False, "value": 5},
            "打錯的欄位": {"answerable": True, "entity": "物件甲", "value_type": "text", "value": "紅色方塊",
                      "sources": ["E1"], "also_accpet": ["紅方塊"]},
        }
        for name, expected in shapes.items():
            with self.subTest(name):
                self.assert_error(case(expected))

    def test_an_answerable_case_missing_a_part_is_an_error(self):
        for field in ("value_type", "value", "sources"):
            with self.subTest(field):
                broken = case()
                del broken["expected"][field]
                self.assert_error(broken)

    def test_an_expected_entity_that_is_not_text_with_content_is_an_error(self):
        for entity in ("", "  ", "\u3000", 5, None, ["物件甲"]):
            with self.subTest(entity=entity):
                broken = case()
                broken["expected"]["entity"] = entity
                # 回答的 entity 寫成一樣的空字串：收下空的預期對象的話這裡會變成通過
                self.assert_error(broken, answer(entity=entity if isinstance(entity, str) else ""))

    def test_an_unknown_value_type_is_an_error(self):
        for value_type in ("time", "DATETIME", "", None):
            with self.subTest(value_type=value_type):
                self.assert_error(expecting(value_type, RIGHT_TIME))

    def test_an_expected_value_its_own_type_cannot_read_is_an_error(self):
        unreadable = (("datetime", "明天晚上"), ("datetime", "2026-12-05"), ("datetime", "2026-12-05T23:59:00"),
                      ("datetime", 20261205), ("date", "12/05"), ("date", RIGHT_TIME), ("number", "很多"),
                      ("number", True), ("number", None), ("number", float("inf")), ("number", float("-inf")),
                      ("number", float("nan")), ("text", ""), ("text", "  "), ("text", 5))
        for value_type, value in unreadable:
            with self.subTest(value_type=value_type, value=value):
                self.assert_error(expecting(value_type, value))

    def test_expected_sources_must_be_in_the_evidence(self):
        for sources in ([], ["E9"], ["E1", "E9"], "E1", [1]):
            with self.subTest(sources=sources):
                broken = case()
                broken["expected"]["sources"] = sources
                self.assert_error(broken)

    def test_also_accept_is_only_for_text_and_only_a_list_of_text(self):
        self.assert_error(expecting("number", 10, also_accept=["十"]))
        self.assert_error(expecting("text", "紅色方塊", also_accept="紅方塊"))
        self.assert_error(expecting("text", "紅色方塊", also_accept=["紅方塊", 5]))
        self.assert_error(expecting("text", "紅色方塊", also_accept=[""]))

    def test_a_case_that_is_not_an_object_is_an_error(self):
        for broken in (None, [], "t1"):
            with self.subTest(broken=broken):
                self.assert_error(broken)

    def test_a_broken_case_is_an_error_whatever_the_model_wrote(self):
        # 題目壞掉是評分這一邊的問題：模型寫得再差也不記成它的 FAIL
        for output in (answer(), "我不知道", REFUSAL, None):
            with self.subTest(output=output):
                self.assert_error(BROKEN_CASE, output)

    def test_a_broken_case_does_not_copy_its_expected_block_into_the_verdict(self):
        unreadable = expecting("datetime", "不該外流的預期值")
        unreadable["expected"]["entity"] = "不該外流的預期對象"
        unknown_type = expecting("不該外流的型別", "不該外流的預期值")
        for name, broken in (("值讀不出來", unreadable), ("型別不認得", unknown_type)):
            with self.subTest(name):
                text = json.dumps(self.assert_error(broken), ensure_ascii=False)
                for hidden in ("不該外流的預期值", "不該外流的預期對象", "不該外流的型別"):
                    self.assertNotIn(hidden, text)

    def test_a_case_for_review_is_never_decided_automatically(self):
        for output in (answer(), answer(value="2026-12-06T23:59:00+08:00"), REFUSAL, "我不知道", answer(extra=1)):
            with self.subTest(output=output):
                self.assertEqual(judged(grade_answer(REVIEW_CASE, output)), ("NEEDS_REVIEW", ALL_NA))
        result = grade_answer(REVIEW_CASE, answer())
        # 解出來的物件照樣給，看的人用得到
        self.assertEqual(parsed(result).get("entity"), "物件甲")
        # 要人看的原因是題目檔裡人寫的字，可能在講證據：判定只說去哪裡看，不抄內文
        self.assertNotIn("兩段證據互相矛盾", json.dumps(result, ensure_ascii=False))
        self.assertIn("題目檔", reason(result, "value"))


def record(case_id, output, status="ok", **more):
    return {"case_id": case_id, "status": status, "output": output, "elapsed_s": 1.5, "error": None, **more}


class ReportTests(unittest.TestCase):
    def setUp(self):
        # c1 答得出來、c2 應該拒答、c3 題目壞掉、c4 答得出來
        self.cases = [case(case_id="c1"), case({"answerable": False}, case_id="c2"),
                      dict(expecting("datetime", "明天晚上"), case_id="c3"), case(case_id="c4")]

    def test_hand_counted_report_with_a_missing_question(self):
        # 4 題、3 筆紀錄：c1 對（PASS）、c2 該拒答卻答了（FAIL）、c3 題目壞掉（ERROR），缺 c4
        records = [record("c1", answer()), record("c2", answer(value=99)), record("c3", answer())]

        report = build_answer_report(self.cases, records)
        summary = report["summary"]

        self.assertEqual((summary["expected"], summary["recorded"]), (4, 3))
        self.assertEqual((summary["missing"], summary["complete"]), (["c4"], False))
        self.assertEqual((summary["PASS"], summary["FAIL"], summary["NEEDS_REVIEW"], summary["ERROR"]), (1, 1, 0, 1))
        # 分母是題目數：不是有結果的 3 題，也不是判得出對錯的 2 題
        self.assertEqual(summary["confirmed_pass"], [1, 4])
        self.assertEqual(summary["failed_criteria"], {"schema": 0, "answerable": 1, "entity": 0, "value": 0, "sources": 0})
        self.assertEqual((summary["duplicates"], summary["unknown"], summary["not_answered"]), ([], [], []))
        self.assertEqual([(r["case_id"], r["verdict"]) for r in report["results"]],
                         [("c1", "PASS"), ("c2", "FAIL"), ("c3", "ERROR")])
        self.assertEqual(report["grader_version"], answer_eval.GRADER_VERSION)

    def test_each_result_holds_only_the_fields_that_may_be_published(self):
        report = build_answer_report(self.cases, [record("c1", answer())])

        self.assertEqual(len(report["results"]), 1)
        self.assertEqual(sorted(report["results"][0]), ["case_id", "criteria", "elapsed_s", "parsed", "status", "verdict"])
        self.assertEqual(report["results"][0]["status"], "ok")
        self.assertEqual(report["results"][0]["elapsed_s"], 1.5)
        # 合契約、不長的回答原樣放
        self.assertEqual(report["results"][0]["parsed"],
                         {"answerable": True, "entity": "物件甲", "value": RIGHT_TIME, "sources": ["E1"]})
        self.assertEqual(verdicts(report["results"][0]), ALL_PASS)

    def test_an_answer_that_breaks_the_format_keeps_its_parsed_object_out_of_the_report(self):
        # 多寫一個欄位照抄整段證據、value 寫成清單：格式不過，解出來的物件整個不進報告（多寫了什麼看經過檔）
        records = [record("c1", answer(quote=EVIDENCE_TEXT)), record("c4", answer(value=[EVIDENCE_TEXT]))]

        report = build_answer_report([self.cases[0], self.cases[3]], records)

        self.assertEqual([(r["verdict"], r["parsed"]) for r in report["results"]], [("FAIL", None), ("FAIL", None)])
        self.assertIn("quote", reason(report["results"][0], "schema"))
        self.assertNotIn(EVIDENCE_TEXT, json.dumps(report, ensure_ascii=False))

    def test_long_text_in_a_well_formed_answer_is_cut_short_in_the_report(self):
        copied = "照抄的證據" * 40 + "尾巴不該進報告"                 # 5×40＋7＝207 字
        records = [record("c1", answer(entity=copied, value=copied, sources=["E1", copied]))]

        report = build_answer_report(self.cases[:1], records)
        result = report["results"][0]
        shown = result["parsed"] or {}

        self.assertEqual(sorted(shown), ["answerable", "entity", "sources", "value"])
        self.assertIs(shown.get("answerable"), True)
        self.assertNotIn("尾巴不該進報告", json.dumps(report, ensure_ascii=False))
        # 截掉了要看得出來：開頭還在，並標原本多長
        for field in ("entity", "value"):
            with self.subTest(field):
                self.assertTrue(shown.get(field, "").startswith("照抄的證據"))
                self.assertIn("207", shown.get(field, ""))
                self.assertLess(len(shown.get(field, "")), 207)
        self.assertEqual(shown.get("sources", [])[:1], ["E1"])
        # 判定看的是沒截的回答
        self.assertEqual(judged(result), failing(entity="FAIL", value="FAIL", sources="FAIL"))

    def test_a_long_list_of_sources_is_cut_short_in_the_report(self):
        cited = [f"S{n:02d}" for n in range(30)]

        report = build_answer_report(self.cases[:1], [record("c1", answer(sources=cited))])
        listed = (report["results"][0]["parsed"] or {}).get("sources", [])

        self.assertEqual(listed[:1], ["S00"])
        self.assertNotIn("S29", listed)
        self.assertLess(len(listed), 30)
        self.assertIn("30", listed[-1] if listed else "")

    def test_one_odd_output_fails_its_own_question_and_the_report_is_still_built(self):
        nan = '{"answerable": true, "entity": "物件甲", "value": NaN, "sources": ["E1"]}'
        # c1 幾萬層沒收尾的括號、c2 拒答對了、c4 的 value 是 NaN
        records = [record("c1", "[" * 100000), record("c2", REFUSAL), record("c4", nan)]

        report = build_answer_report([self.cases[0], self.cases[1], self.cases[3]], records)

        self.assertEqual([(r["case_id"], r["verdict"]) for r in report["results"]],
                         [("c1", "FAIL"), ("c2", "PASS"), ("c4", "FAIL")])
        self.assertEqual(report["summary"]["failed_criteria"],
                         {"schema": 2, "answerable": 0, "entity": 0, "value": 0, "sources": 0})
        self.assertEqual(report["summary"]["confirmed_pass"], [1, 3])
        # 那個 NaN 沒有跟著進報告：整份寫得成標準的 JSON（有 NaN 的話這一行會丟 ValueError）
        self.assertIsNone(report["results"][2]["parsed"])
        json.dumps(report, allow_nan=False)

    def test_the_report_holds_no_evidence_text_and_no_raw_output(self):
        records = [record("c1", "這句話不該進報告。\n" + answer()),
                   record("c2", "我覺得答不出來，這句也不該進報告"),
                   record("c3", answer()),
                   record("c4", "", status="error", error="連不上後端，這句也不該進報告")]

        report = build_answer_report(self.cases, records)
        text = json.dumps(report, ensure_ascii=False)

        # 報告不是空的：四題都在、解出來的物件也在
        self.assertEqual([r["case_id"] for r in report["results"]], ["c1", "c2", "c3", "c4"])
        self.assertIn("物件甲", text)
        # 題目壞掉的那一題（c3）：寫壞的預期值不抄進報告
        self.assertNotIn("明天晚上", text)
        self.assertNotIn(EVIDENCE_TEXT, text)
        self.assertNotIn("測試物件乙沒有期限", text)
        self.assertNotIn("不該進報告", text)
        self.assertNotIn("測試物件甲的期限是什麼時候", text)

    def test_a_complete_run_is_complete(self):
        records = [record("c1", answer()), record("c2", REFUSAL), record("c3", answer()), record("c4", answer())]

        summary = build_answer_report(self.cases, records)["summary"]

        self.assertEqual((summary["expected"], summary["recorded"], summary["missing"], summary["complete"]),
                         (4, 4, [], True))
        self.assertEqual((summary["PASS"], summary["ERROR"], summary["confirmed_pass"]), (3, 1, [3, 4]))

    def test_missing_questions_and_results_follow_the_order_of_the_paper(self):
        paper = [self.cases[i] for i in (3, 1, 0, 2)]                  # c4、c2、c1、c3
        report = build_answer_report(paper, [record("c1", answer())])

        self.assertEqual(report["summary"]["missing"], ["c4", "c2", "c3"])
        records = [record("c1", answer()), record("c2", REFUSAL), record("c4", answer())]
        self.assertEqual([r["case_id"] for r in build_answer_report(paper, records)["results"]], ["c4", "c2", "c1"])

    def test_a_repeated_record_is_listed_and_the_last_one_counts(self):
        # c1 先答對、後來那筆答錯：算後面那筆
        records = [record("c1", answer()), record("c2", REFUSAL), record("c1", answer(value="2026-12-06T23:59:00+08:00"))]

        report = build_answer_report(self.cases[:2], records)
        summary = report["summary"]

        self.assertEqual(summary["duplicates"], ["c1"])
        self.assertEqual((summary["expected"], summary["recorded"], summary["complete"]), (2, 2, True))
        self.assertEqual((summary["PASS"], summary["FAIL"], summary["confirmed_pass"]), (1, 1, [1, 2]))
        self.assertEqual([(r["case_id"], r["verdict"]) for r in report["results"]], [("c1", "FAIL"), ("c2", "PASS")])
        self.assertEqual(summary["failed_criteria"]["value"], 1)

    def test_a_later_timeout_counts_even_when_an_earlier_record_answered(self):
        # 同一題先答對、後來那筆是逾時：照樣算後面那筆，不挑有回答的
        report = build_answer_report(self.cases[:1], [record("c1", answer()), record("c1", "", status="timeout")])
        summary = report["summary"]

        self.assertEqual((summary["duplicates"], summary["not_answered"]), (["c1"], ["c1"]))
        self.assertEqual((report["results"][0]["verdict"], summary["PASS"], summary["confirmed_pass"]), ("FAIL", 0, [0, 1]))

    def test_a_record_without_a_status_is_not_an_answer(self):
        report = build_answer_report(self.cases[:1], [{"case_id": "c1", "output": answer()}])
        summary = report["summary"]

        self.assertEqual((report["results"][0]["verdict"], verdicts(report["results"][0])), ("FAIL", ALL_NA))
        self.assertEqual((summary["not_answered"], summary["confirmed_pass"]), (["c1"], [0, 1]))

    def test_a_record_that_cannot_be_matched_to_a_question_is_refused(self):
        broken = {"沒有 case_id": {"status": "ok", "output": answer()}, "case_id 不是字串": record(5, answer()),
                  "不是物件": "c1"}
        for name, bad in broken.items():
            with self.subTest(name):
                with self.assertRaises(ValueError) as caught:
                    build_answer_report(self.cases, [record("c1", answer()), bad])
                # 講得出是第幾筆
                self.assertIn("第 2 筆", str(caught.exception))

    def test_records_that_are_not_on_the_paper_are_listed_and_not_counted(self):
        records = [record("zz", answer()), record("c1", answer()), record("old", answer()), record("zz", answer())]

        summary = build_answer_report(self.cases[:2], records)["summary"]

        self.assertEqual(summary["unknown"], ["zz", "old"])
        # 不在題目上的重複了也照列
        self.assertEqual(summary["duplicates"], ["zz"])
        self.assertEqual((summary["expected"], summary["recorded"], summary["missing"]), (2, 1, ["c2"]))
        self.assertEqual((summary["PASS"], summary["confirmed_pass"]), (1, [1, 2]))

    def test_enough_records_do_not_make_up_for_a_missing_question(self):
        # 筆數和題數一樣多，但 c2 沒紀錄
        summary = build_answer_report(self.cases[:2], [record("c1", answer()), record("zz", answer())])["summary"]

        self.assertEqual((summary["recorded"], summary["missing"], summary["complete"]), (1, ["c2"], False))

    def test_timeouts_and_errors_stay_in_the_denominator_and_never_pass(self):
        # c1 逾時、c2 出錯（就算留下的輸出是對的也不算）、c4 答對
        records = [record("c1", answer(), status="timeout"), record("c2", REFUSAL, status="error", error="連不上"),
                   record("c4", answer())]

        report = build_answer_report([self.cases[0], self.cases[1], self.cases[3]], records)
        summary = report["summary"]

        self.assertEqual(summary["not_answered"], ["c1", "c2"])
        self.assertEqual((summary["expected"], summary["recorded"], summary["complete"]), (3, 3, True))
        self.assertEqual((summary["PASS"], summary["FAIL"], summary["NEEDS_REVIEW"], summary["ERROR"]), (1, 2, 0, 0))
        self.assertEqual(summary["confirmed_pass"], [1, 3])
        # 沒回答不是哪一項規則沒過：逐項都沒判
        self.assertEqual(summary["failed_criteria"], dict.fromkeys(CRITERIA, 0))
        self.assertEqual([r["status"] for r in report["results"]], ["timeout", "error", "ok"])
        for unanswered in report["results"][:2]:
            with self.subTest(unanswered["case_id"]):
                self.assertEqual((unanswered["verdict"], unanswered["parsed"]), ("FAIL", None))
                self.assertEqual(verdicts(unanswered), ALL_NA)

    def test_an_unanswered_question_is_never_left_for_review_or_blamed_when_the_case_is_broken(self):
        cases = [dict(REVIEW_CASE), dict(BROKEN_CASE)]             # t3 要人看、t4 題目壞掉
        records = [record("t3", "", status="timeout"), record("t4", "", status="timeout")]

        report = build_answer_report(cases, records)

        # 沒有回答可以看：不排進要人看的；題目壞掉的照樣是題目的問題
        self.assertEqual([(r["case_id"], r["verdict"]) for r in report["results"]], [("t3", "FAIL"), ("t4", "ERROR")])
        self.assertEqual(report["summary"]["not_answered"], ["t3", "t4"])
        self.assertEqual(report["summary"]["confirmed_pass"], [0, 2])

    def test_questions_for_review_are_counted_apart_and_are_not_passes(self):
        cases = [case(case_id="c1"), dict(REVIEW_CASE)]
        summary = build_answer_report(cases, [record("c1", answer()), record("t3", answer())])["summary"]

        self.assertEqual((summary["PASS"], summary["NEEDS_REVIEW"], summary["confirmed_pass"]), (1, 1, [1, 2]))
        self.assertEqual(summary["failed_criteria"], dict.fromkeys(CRITERIA, 0))

    def test_failed_criteria_count_questions_per_criterion(self):
        cases = [case(case_id=f"c{n}") for n in range(1, 6)]
        records = [
            record("c1", "沒有 JSON"),                                                    # schema
            record("c2", answer(entity="物件乙", value="2026-12-06T23:59:00+08:00")),     # entity、value
            record("c3", answer(value="2026-12-05")),                                    # value
            record("c4", answer(sources=["E9"])),                                        # sources
            record("c5", REFUSAL),                                                       # answerable
        ]

        summary = build_answer_report(cases, records)["summary"]

        self.assertEqual(summary["failed_criteria"], {"schema": 1, "answerable": 1, "entity": 1, "value": 2, "sources": 1})
        self.assertEqual((summary["FAIL"], summary["confirmed_pass"]), (5, [0, 5]))

    def test_no_questions_gives_no_ratio(self):
        summary = build_answer_report([], [])["summary"]

        self.assertEqual((summary["expected"], summary["recorded"], summary["missing"], summary["complete"]),
                         (0, 0, [], True))
        self.assertIsNone(summary["confirmed_pass"])
        self.assertEqual((summary["PASS"], summary["FAIL"], summary["NEEDS_REVIEW"], summary["ERROR"]), (0, 0, 0, 0))
        # 沒有題目卻有紀錄：全部都是不在題目上的
        self.assertEqual(build_answer_report([], [record("c1", answer())])["summary"]["unknown"], ["c1"])

    def test_no_records_names_every_question_as_missing(self):
        summary = build_answer_report(self.cases, [])["summary"]

        self.assertEqual((summary["expected"], summary["recorded"], summary["complete"]), (4, 0, False))
        self.assertEqual(summary["missing"], ["c1", "c2", "c3", "c4"])
        self.assertEqual(summary["confirmed_pass"], [0, 4])

    def test_a_paper_with_repeated_or_missing_ids_is_refused(self):
        with self.assertRaises(ValueError):
            build_answer_report([case(case_id="c1"), case(case_id="c1")], [])
        nameless = case()
        del nameless["case_id"]
        with self.assertRaises(ValueError):
            build_answer_report([nameless], [])


if __name__ == "__main__":
    unittest.main()
