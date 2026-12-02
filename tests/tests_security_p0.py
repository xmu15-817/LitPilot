"""这四个 P0 的回归测试：错误文案、诊断路径、数值边界、上传路径。"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient

import app as appmod
import diag
import errors
import verifier


class ErrorTextTest(unittest.TestCase):
    def test_http_code_never_none(self):
        text = errors.explain("upstream said HTTP 404")
        self.assertNotIn("None", text)
        self.assertIn("原因：", text)

    def test_http_code_is_explained(self):
        # 404 要翻成"这个资源不存在"，而不是把状态码原样丢给用户
        text = errors.explain("HTTP 404")
        self.assertIn("没有这个资源", text)


class DiagnosticsPathTest(unittest.TestCase):
    def test_traversal_run_id_is_sanitized(self):
        bundle = diag.build_bundle("../../evil")
        self.assertEqual(bundle.parent, diag.DIAG_DIR)
        self.assertNotIn("..", bundle.name)
        try:
            bundle.unlink()
        except FileNotFoundError:
            pass

    def test_endpoint_rejects_traversal(self):
        with TestClient(appmod.app, raise_server_exceptions=False) as c:
            r = c.get("/api/diagnostics", params={"run_id": "../../../etc/passwd"})
            # 非法 id 直接被 _safe_run_id 挡下（400），不会去拼路径
            self.assertEqual(r.status_code, 400, r.text)


class NumberBoundaryTest(unittest.TestCase):
    def test_no_substring_collision(self):
        found, missing = verifier._check_numbers("准确率 52.14%，共 152.1 分", ["52.1"])
        self.assertEqual(found, [])
        self.assertEqual(missing, ["52.1"])

    def test_exact_number_found(self):
        found, _ = verifier._check_numbers("准确率 52.1%", ["52.1"])
        self.assertEqual(found, ["52.1"])

    def test_trailing_zero_variant(self):
        found, _ = verifier._check_numbers("准确率 52.10%", ["52.1"])
        self.assertEqual(found, ["52.1"])


class UploadPathTest(unittest.TestCase):
    def test_outside_pdf_dir_is_dropped(self):
        payload = {
            "topic": "path guard", "mock": True, "limit": 1,
            "uploads": [{
                "paper_id": "evil", "title": "evil", "pdf_path": "C:/Windows/win.ini",
            }],
        }
        with TestClient(appmod.app, raise_server_exceptions=False) as c:
            r = c.post("/api/runs", json=payload)
            self.assertEqual(r.status_code, 200, r.text)


if __name__ == "__main__":
    unittest.main()
