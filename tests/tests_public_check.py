"""公开性检查器的单元测试（临时目录里造样本，不写仓库根目录）。"""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import scripts.check_public as cp


class ScanTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _scan(self, text: str, name: str = "sample.py"):
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        return cp.scan([path], root=self.root)

    def test_windows_user_path(self):
        hits = self._scan('SRC = r"C:\\Users\\alice\\project\\x"\n')
        self.assertTrue(hits)
        self.assertEqual(hits[0][2], "本机绝对路径")

    def test_ssh_key_name(self):
        hits = self._scan('key = "$env:USERPROFILE/.ssh/id_ed25519"\n')
        self.assertTrue(any(h[2] in ("用户目录变量", "私钥目录") for h in hits))

    def test_api_key(self):
        hits = self._scan('KEY = "sk-abcdef0123456789abcdef"\n')
        self.assertTrue(any(h[2] == "API Key" for h in hits))

    def test_private_key_block(self):
        hits = self._scan("-----BEGIN OPENSSH PRIVATE KEY-----\n")
        self.assertTrue(any(h[2] == "私钥内容" for h in hits))

    def test_allow_marker(self):
        hits = self._scan('SRC = "C:\\\\Users\\\\alice\\\\x"  # public-check: allow\n')
        self.assertEqual(hits, [])

    def test_clean_file(self):
        hits = self._scan("def f():\n    return 42\n")
        self.assertEqual(hits, [])


class CliTest(unittest.TestCase):
    def test_cli_runs(self):
        res = subprocess.run(
            [sys.executable, "scripts/check_public.py"],
            cwd=cp.ROOT, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
        )
        self.assertIn(res.returncode, (0, 1))
        self.assertIn("公开性检查", (res.stdout or "") + (res.stderr or ""))


if __name__ == "__main__":
    unittest.main()
