"""OCR 兜底路径的单元测试（不需要真的 PDF）。"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import uploads


class OcrFallbackTest(unittest.TestCase):
    def test_ocr_missing_dependency_is_silent(self):
        # 依赖不在时返回空串，而不是抛异常
        real = uploads._ocr_pdf
        try:
            import builtins
            real_import = builtins.__import__

            def fake_import(name, *a, **kw):
                if name.startswith("rapidocr") or name.startswith("pypdfium2"):
                    raise ImportError(name)
                return real_import(name, *a, **kw)

            builtins.__import__ = fake_import
            try:
                self.assertEqual(uploads._ocr_pdf(b"%PDF-1.4 fake"), "")
            finally:
                builtins.__import__ = real_import
        finally:
            uploads._ocr_pdf = real

    def test_text_layer_wins_when_long_enough(self):
        long_text = "Abstract " + ("body " * 200)
        uploads._pdf_text = lambda data: long_text
        try:
            text, how = uploads._extract_text(b"%PDF-1.4")
            self.assertEqual(how, "pdf-text")
            self.assertEqual(text, long_text)
        finally:
            import importlib
            importlib.reload(uploads)

    def test_empty_pdf_gives_no_text(self):
        text, how = uploads._extract_text(b"%PDF-1.4 not really a pdf")
        self.assertEqual(text.strip(), "")
        self.assertIn(how, ("pdf-text", "ocr"))


if __name__ == "__main__":
    unittest.main()
