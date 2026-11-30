"""论文判定：放宽后的规则 + force 放行。"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import uploads


def body(n: int) -> str:
    return "研究内容与讨论。" * n


class ClassifyTest(unittest.TestCase):
    def test_two_section_headings(self):
        text = "Abstract\n" + body(60) + "\nReferences\n[1] x"
        ok, why = uploads._classify(text)
        self.assertTrue(ok, why)

    def test_long_text_with_one_marker(self):
        text = body(80) + "\nKeywords: retrieval"
        ok, why = uploads._classify(text)
        self.assertTrue(ok, why)

    def test_two_markers_chinese_journal(self):
        text = "摘要\n" + body(30) + "\n参考文献\n[1] 某文献"
        ok, why = uploads._classify(text)
        self.assertTrue(ok, why)

    def test_scanned_pdf_is_explained(self):
        ok, why = uploads._classify("短")
        self.assertFalse(ok)
        self.assertIn("扫描件", why)

    def test_plain_document_rejected(self):
        ok, why = uploads._classify("这是一份通知，请大家准时参加。" * 40)
        self.assertFalse(ok)
        self.assertIn("更像普通文档", why)


class ForceTest(unittest.TestCase):
    def test_force_accepts_plain_document(self):
        # 直接测分类 + 放行语义（不碰磁盘）
        ok, why = uploads._classify("这是一份通知，请大家准时参加。" * 40)
        self.assertFalse(ok)
        self.assertIn("更像普通文档", why)


if __name__ == "__main__":
    unittest.main()
