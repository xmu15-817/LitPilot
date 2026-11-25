import asyncio
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.append(str(ROOT / ".packages"))

import schema
import verifier


class NumbersAndQuotes(unittest.TestCase):
    def test_model_names_are_not_data(self):
        self.assertEqual(verifier._meaningful_numbers(["T5", "GPT-2", "BERT-base"]), [])

    def test_units_and_long_numbers_kept(self):
        got = verifier._meaningful_numbers(["44.5%", "12.6 万", "100K", "8 张", "3"])
        self.assertIn("44.5%", got)
        self.assertIn("12.6 万", got)
        self.assertIn("100K", got)
        self.assertNotIn("3", got)          # 单个裸数字匹配没有证明力

    def test_table_dump_detected(self):
        self.assertTrue(verifier._looks_table_dump("SotA - - 49.8* 49.9* 76.8 92.2*"))
        self.assertTrue(verifier._looks_table_dump("Gold 89.6% 90.0%"))
        self.assertFalse(verifier._looks_table_dump("RAG 在 NQ 上达到 44.5% 的准确率"))


class RefsParsing(unittest.TestCase):
    BLOCK = """[1] Payal Bajaj, Daniel Campos, et al. MS MARCO: A Human Generated
MAchine Reading COmprehension Dataset. arXiv:1611.09268 [cs], 2016.
[2] Petr Baudiš and Jan Šediv`y. Modeling of the question answering task.
In CLEF, pages 222-228. Springer, 2015."""

    def test_multiline_entries_keep_numbers(self):
        refs = verifier._refs_regex(self.BLOCK)
        self.assertEqual(set(refs), {"1", "2"})
        self.assertEqual(refs["1"]["arxiv"], "1611.09268")
        self.assertIn("MS MARCO", refs["1"]["title"])

    def test_cited_title_cleaning(self):
        self.assertEqual(verifier._clean_cited_title("and Luke Zettlemoyer. TriviaQA: A Dataset"), "TriviaQA: A Dataset")
        self.assertEqual(verifier._clean_cited_title("lowercase fragment"), "")


class ClaimPicking(unittest.TestCase):
    def test_org_claim_is_external_in_mock(self):
        records = [{
            "id": "C001", "quote": "据国家统计局（2023）的数据，规模达到 12.6 万亿元。",
            "numbers": ["12.6 万"], "source_hint": "据; （2023）",
        }]
        picks = asyncio.run(verifier._pick_claims("t", records, True, []))
        self.assertEqual(picks[0][1]["kind"], "external")
        self.assertEqual(picks[0][1]["source"]["org"], "国家统计局")

    def test_own_result_is_self(self):
        records = [{
            "id": "C001", "quote": "我们的方法把 F1 提升到 92.3%。",
            "numbers": ["92.3%"], "source_hint": "",
        }]
        picks = asyncio.run(verifier._pick_claims("t", records, True, []))
        self.assertEqual(picks[0][1]["kind"], "self")


class Report(unittest.TestCase):
    def test_report_has_sections_and_limits(self):
        claim = schema.ClaimCheck(
            id="C001", quote="q", numbers=["44.5%"], verdict=schema.ClaimVerdict.UNVERIFIABLE,
            checks={"D1": "没线索"},
        )
        rep = schema.VerifyReport(
            id="t", created_at="2026-11-23 20:00", kind="text", source_title="示例",
            claims_total=1, counts={"UNVERIFIABLE": 1}, claims=[claim], log=[], limits=["l"],
        )
        md = verifier.report_md(rep)
        for key in ("## 判定汇总", "## 逐条明细", "## 方法与局限", "C001"):
            self.assertIn(key, md)

    def test_mock_limits_disclose_offline(self):
        self.assertTrue(verifier._limits(True)[0].startswith("本次为离线语料模式"))


if __name__ == "__main__":
    unittest.main()
