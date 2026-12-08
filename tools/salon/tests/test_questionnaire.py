import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import questionnaire as qn  # noqa: E402

BM = json.loads((ROOT / "benchmarks.json").read_text(encoding="utf-8"))


def fill(text: str, answers: dict, remarks: dict | None = None) -> str:
    """生成した質問票の「回答：」「備考：」を埋める。answers は {"Q3": "b", ...}"""
    out, cur = [], None
    for line in text.replace("\r\n", "\n").split("\n"):
        m = re.match(r"【(Q\d+)】", line)
        if m:
            cur = m.group(1)
        if line.startswith("回答：") and cur in answers:
            line = f"回答：{answers[cur]}"
        if line.startswith("備考：") and remarks and cur in remarks:
            line = f"備考：{remarks[cur]}"
        out.append(line)
    return "\n".join(out)


BASE = qn.generate_txt("A01")


def run(answers, remarks=None):
    p = qn.parse_txt(fill(BASE, answers, remarks))
    a, skips = qn.build_answers(p)
    res = qn.fc.run(a, BM)
    return p, a, skips, res


# 全体を埋めた回答（架空）：月商150万・キャッシュレス70%・3.24%・予約が重複(安い方3,500)・使っていないツール5,500・
# 使っていない回線・電気48,000円/1,500kWh・媒体80,000円で新規1〜5人・税理士年25万円（記帳込み・従業員あり）
FULL = {"Q1": "a", "Q2": "a", "Q3": "b", "Q4": "d", "Q5": "b", "Q6": "a", "Q7": "b", "Q8": "b", "Q9": "b", "Q10": "c",
        "Q11": "b", "Q12": "b", "Q13": "b", "Q14": "c", "Q15": "48,000円", "Q16": "1500", "Q17": "b", "Q18": "c",
        "Q19": "b", "Q20": "c", "Q21": "b", "Q22": "b", "Q23": "e", "Q24": "a", "Q25": "a"}


class GenerateTest(unittest.TestCase):
    def test_all_questions_and_header(self):
        t = BASE.replace("\r\n", "\n")
        self.assertEqual(len(set(re.findall(r"【(Q\d+)】", t))), len(qn.QUESTIONS))
        self.assertIn("AI（Claude）", t)            # 処理方法を回答者に正直に伝える
        self.assertIn("店舗コード（運営側が決めた記号です。変えないでください）：A01", t)
        self.assertIn("お店の名前", t)

    def test_conditional_text_is_derived_from_options(self):
        t = BASE.replace("\r\n", "\n")
        self.assertIn("（Q7でb・c・d・eを選んだ方のみ）", t)
        self.assertIn("（Q17でb・cを選んだ方のみ）", t)
        self.assertIn("（Q23でb・c・d・e・fを選んだ方のみ）", t)

    def test_unknown_option_is_last_and_none_valued(self):
        for q in qn.QUESTIONS:
            if q.kind == "single" and q.key not in ("type", "stores"):
                self.assertEqual(q.opts[-1], (qn.UNKNOWN, None), q.id)

    def test_crlf_and_bom_when_written(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "q.txt"
            f.write_bytes(qn.generate_txt("A01").encode("utf-8-sig"))
            b = f.read_bytes()
            self.assertTrue(b.startswith(b"\xef\xbb\xbf"))
            self.assertIn(b"\r\n", b)
            self.assertEqual(qn.parse_txt(qn.read_text_auto(f)).code, "A01")


class ParseTest(unittest.TestCase):
    def ans(self, q, raw):
        return qn.parse_txt(fill(BASE, {q: raw})).answers[q]

    def test_letter_variants(self):
        for raw in ("b", "B", "ｂ", "b.", "(b)", "b です", "b. 100万〜200万円未満"):
            with self.subTest(raw=raw):
                a = self.ans("Q3", raw)
                self.assertEqual((a.status, a.value), ("ok", 1_500_000))

    def test_blank_unknown_invalid(self):
        self.assertEqual(self.ans("Q3", "").status, "blank")
        self.assertEqual(self.ans("Q3", "g").status, "unknown")
        self.assertEqual(self.ans("Q3", "わからない").status, "unknown")
        self.assertEqual(self.ans("Q3", "b,c").status, "invalid")
        self.assertEqual(self.ans("Q3", "z").status, "invalid")
        self.assertEqual(self.ans("Q3", "ab").status, "invalid")
        self.assertEqual(self.ans("Q3", "たぶん多い").status, "invalid")

    def test_number_variants(self):
        for raw, v in (("48000", 48000), ("48,000円", 48000), ("４８，０００", 48000), ("約 1500 kWh", 1500)):
            with self.subTest(raw=raw):
                self.assertEqual(self.ans("Q15", raw).value, v)
        self.assertEqual(self.ans("Q15", "不明").status, "unknown")
        self.assertEqual(self.ans("Q15", "たくさん").status, "invalid")

    def test_remarks_multiline_and_footer_excluded(self):
        p = qn.parse_txt(fill(BASE, {"Q25": "a"}, {"Q25": "パート2名\n今年から1名増えました"}))
        self.assertIn("パート2名", p.remarks["Q25"])
        self.assertIn("1名増えました", p.remarks["Q25"])
        self.assertNotIn("ご協力ありがとうございました", p.remarks["Q25"])

    def test_cp932_file(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "q.txt"
            f.write_bytes(fill(BASE, {"Q3": "b"}).encode("cp932", errors="replace"))
            self.assertEqual(qn.parse_txt(qn.read_text_auto(f)).answers["Q3"].value, 1_500_000)

    def test_deleted_question_block_is_reported(self):
        t = fill(BASE, {})
        t = re.sub(r"【Q9】.*?(?=【Q10】)", "", t, flags=re.S)
        self.assertTrue(any("Q9" in i for i in qn.parse_txt(t).issues))


class BuildTest(unittest.TestCase):
    def test_full_answers_hit_every_area(self):
        _, a, skips, res = run(FULL)
        self.assertEqual(skips, [])
        areas = {i.area for i in res.items}
        self.assertEqual(areas, {"決済", "予約・POS・SaaS", "通信", "電気", "集客", "税理士・記帳"})

    def test_payment_numbers(self):
        # 月商150万×70%=105万。(3.24−2.98)%=2,730→2,700、(3.24−2.48)%=7,980→8,000
        _, _, _, res = run(FULL)
        it = next(i for i in res.items if i.area == "決済")
        self.assertEqual((it.monthly_low, it.monthly_high), (2700, 8000))

    def test_unused_tool_not_double_counted(self):
        _, _, _, res = run({**FULL, "Q7": "e", "Q9": "b"})
        confirmed = [i for i in res.items if i.confidence == "確定" and "ツール" in i.title]
        self.assertEqual(len(confirmed), 1)

    def test_conditional_answers_ignored_when_not_needed(self):
        _, a, _, res = run({**FULL, "Q7": "a", "Q9": "a", "Q11": "a"})
        self.assertEqual(a["tools"], [])
        self.assertNotIn("予約・POS・SaaS", {i.area for i in res.items})
        self.assertFalse(any(not l["in_use"] for l in a["telecom"]["lines"]))

    def test_unknown_is_not_guessed(self):
        _, a, skips, res = run({**FULL, "Q5": "e"})
        self.assertNotIn("payment", a)
        self.assertNotIn("決済", {i.area for i in res.items})
        self.assertTrue(any("決済" in s for s in skips))

    def test_unknown_revenue_skips_payment_and_accounting(self):
        _, a, skips, res = run({**FULL, "Q3": "g"})
        self.assertEqual(a["monthly_revenue"], 0)
        self.assertNotIn("accounting", a)
        self.assertNotIn("税理士・記帳", {i.area for i in res.items})
        self.assertTrue(any("月商" in s for s in skips))

    def test_media_without_unit_economics_does_not_claim_waste(self):
        _, a, skips, res = run({**FULL, "Q20": "", "Q21": "", "Q22": ""})
        self.assertEqual(a["media"], [])
        self.assertNotIn("集客", {i.area for i in res.items})
        self.assertTrue(any("客単価" in s for s in skips))

    def test_media_zero_new_needs_no_unit_economics(self):
        _, a, _, res = run({**FULL, "Q19": "a", "Q20": "", "Q21": "", "Q22": ""})
        it = next(i for i in res.items if i.area == "集客")
        self.assertEqual(it.confidence, "要確認")

    def test_no_accountant_gives_no_accounting_item(self):
        _, a, _, res = run({**FULL, "Q23": "a", "Q24": "", "Q25": ""})
        self.assertNotIn("accounting", a)

    def test_empty_questionnaire_does_not_crash(self):
        p = qn.parse_txt(BASE)
        a, skips = qn.build_answers(p)
        res = qn.fc.run(a, BM)
        self.assertEqual((res.items, res.monthly_high), ([], 0))
        self.assertGreater(len(skips), 3)


class CliTest(unittest.TestCase):
    def test_generate_and_parse_via_cli(self):
        with tempfile.TemporaryDirectory() as d:
            q, md, js = Path(d) / "q.txt", Path(d) / "r.md", Path(d) / "r.json"
            subprocess.run([sys.executable, str(ROOT / "questionnaire.py"), "generate", "--code", "A01", "-o", str(q)], check=True)
            q.write_bytes(fill(qn.read_text_auto(q), FULL, {"Q23": "実際は24万円"}).encode("utf-8-sig"))
            subprocess.run([sys.executable, str(ROOT / "questionnaire.py"), "parse", str(q), "--out-md", str(md), "--out-json", str(js)], check=True)
            text = md.read_text(encoding="utf-8")
            self.assertIn("読み取り結果の確認", text)
            self.assertIn("概算", text)
            self.assertIn("実際は24万円", text)
            self.assertIn("A01", text)
            self.assertGreater(json.loads(js.read_text(encoding="utf-8"))["result"]["monthly_high"], 0)


if __name__ == "__main__":
    unittest.main()
