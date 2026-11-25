"""模型端点的自动切换（主 → 备）不能靠嘴说，要有用例证明它真的换了。"""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.append(str(ROOT / ".packages"))  # httpx 只装在 .packages 里（.venv 是 3.13）

import llm  # noqa: E402


class _Resp:
    def __init__(self, code: int, body: dict | None = None):
        self.status_code = code
        self._body = body or {}

    def json(self) -> dict:
        return self._body


class _Client:
    """替身：按 URL 决定返回什么，并把调用过的地址记下来。"""

    calls: list[str] = []

    def __init__(self, handler, *args, **kwargs):
        self.handler = handler

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, json=None, headers=None):
        _Client.calls.append(url)
        return self.handler(url)


def _ok(url: str) -> _Resp:
    return _Resp(200, {"choices": [{"message": {"content": '{"q": "ok"}'}}], "usage": {}})


class Targets(unittest.TestCase):
    def test_primary_only_when_backup_not_configured(self):
        # config.llm_ready / targets 都在 import 时绑定了模块级变量：测试必须把
        # primary 的 key 也 patch 进 llm 命名空间，不能依赖 .env 里恰好有真 key
        #（占位符 key 现在在 config 里就被视为未配置）。
        with (
            mock.patch.object(llm, "DEEPSEEK_API_KEY", "test-key"),
            mock.patch.object(llm, "BACKUP_READY", False),
        ):
            names = [t["name"] for t in llm.targets()]
        self.assertEqual(names, ["primary"])

    def test_backup_appended_when_configured(self):
        with (
            mock.patch.object(llm, "DEEPSEEK_API_KEY", "test-key"),
            mock.patch.object(llm, "BACKUP_READY", True),
            mock.patch.object(llm, "DEEPSEEK_BACKUP_BASE_URL", "http://backup.test/v1"),
            mock.patch.object(llm, "DEEPSEEK_BACKUP_API_KEY", "bk"),
            mock.patch.object(llm, "DEEPSEEK_BACKUP_MODEL", "small-model"),
        ):
            targets = llm.targets()
        self.assertEqual([t["name"] for t in targets], ["primary", "backup"])
        self.assertEqual(targets[1]["model"], "small-model")
        self.assertEqual(targets[1]["base_url"], "http://backup.test/v1")


class Failover(unittest.TestCase):
    def setUp(self):
        _Client.calls = []
        llm.reset_usage()

    def _run(self, handler):
        # chat_json 的闸门读的是 config.llm_ready（从 config import 进来的名字），
        # 不 patch 它的话，.env 没配真 key 时这组用例会整体报"key 未配置"。
        with (
            mock.patch.object(llm, "llm_ready", lambda: True),
            mock.patch.object(llm, "DEEPSEEK_API_KEY", "test-key"),
            mock.patch.object(llm.httpx, "AsyncClient", lambda *a, **k: _Client(handler)),
        ):
            return asyncio.run(llm.chat_json("sys", "user", retries=0))

    def _with_backup(self):
        return (
            mock.patch.object(llm, "BACKUP_READY", True),
            mock.patch.object(llm, "DEEPSEEK_BACKUP_BASE_URL", "http://backup.test/v1"),
            mock.patch.object(llm, "DEEPSEEK_BACKUP_API_KEY", "bk"),
        )

    def test_primary_failure_falls_through_to_backup(self):
        p1, p2, p3 = self._with_backup()
        with p1, p2, p3:
            out = self._run(
                lambda url: _Resp(500) if "deepseek" in url.lower() else _ok(url)
            )
        self.assertEqual(out, {"q": "ok"})
        self.assertEqual(llm.USAGE["backup_calls"], 1)
        self.assertTrue(any("backup.test" in c for c in _Client.calls))

    def test_backup_not_used_when_primary_works(self):
        p1, p2, p3 = self._with_backup()
        with p1, p2, p3:
            self._run(_ok)
        self.assertEqual(llm.USAGE["backup_calls"], 0)
        self.assertFalse(any("backup.test" in c for c in _Client.calls))

    def test_both_failing_reports_every_endpoint(self):
        p1, p2, p3 = self._with_backup()
        with p1, p2, p3, self.assertRaises(llm.LLMError) as ctx:
            self._run(lambda url: _Resp(503))
        msg = str(ctx.exception)
        self.assertIn("primary", msg)
        self.assertIn("backup", msg)


if __name__ == "__main__":
    unittest.main()
