"""错误人话化：单测 + 接口契约。"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient

import app as appmod
import errors


class ExplainTest(unittest.TestCase):
    def test_rate_limit(self):
        text = errors.explain("RuntimeError: OpenAlex HTTP 429")
        self.assertIn("原因：", text)
        self.assertIn("建议：", text)
        self.assertNotIn("RuntimeError", text)

    def test_pdf(self):
        self.assertIn("PDF", errors.explain("EOF marker not found"))

    def test_json(self):
        self.assertIn("JSON", errors.explain("Expecting value: line 1 column 1 (char 0)"))

    def test_api_key(self):
        self.assertIn("API Key", errors.explain("Invalid API key"))

    def test_traceback_is_internal(self):
        self.assertIn("内部", errors.explain("Traceback (most recent call last):\n  File x"))

    def test_chinese_passes_through(self):
        self.assertEqual(errors.explain("非法的 run_id"), "非法的 run_id")
        self.assertEqual(errors.explain("结果文件不存在"), "结果文件不存在")

    def test_unknown_keeps_technical_hint(self):
        text = errors.explain("some weird transport failure")
        self.assertIn("建议：", text)


class ApiErrorShapeTest(unittest.TestCase):
    def test_chinese_detail_untouched(self):
        with TestClient(appmod.app, raise_server_exceptions=False) as c:
            r = c.post("/api/runs", json={"topic": ""})
            self.assertEqual(r.status_code, 400)
            self.assertEqual(r.json()["detail"], "topic 不能为空")

    def test_unknown_404_is_explained(self):
        with TestClient(appmod.app, raise_server_exceptions=False) as c:
            r = c.get("/no-such-page")
            self.assertEqual(r.status_code, 404)
            detail = r.json()["detail"]
            self.assertIn("原因：", detail)
            self.assertIn("建议：", detail)


if __name__ == "__main__":
    unittest.main()
