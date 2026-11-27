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

import config  # noqa: E402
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
        # llm 现在每次读 config 的属性（网页里填的 key 才能热生效），所以用例 patch
        # 的是 config，不是 llm——patch llm 已经管不到 targets() 了。
        with (
            mock.patch.object(config, "DEEPSEEK_API_KEY", "test-key"),
            mock.patch.object(config, "BACKUP_READY", False),
        ):
            names = [t["name"] for t in llm.targets()]
        self.assertEqual(names, ["primary"])

    def test_backup_appended_when_configured(self):
        with (
            mock.patch.object(config, "DEEPSEEK_API_KEY", "test-key"),
            mock.patch.object(config, "BACKUP_READY", True),
            mock.patch.object(config, "DEEPSEEK_BACKUP_BASE_URL", "http://backup.test/v1"),
            mock.patch.object(config, "DEEPSEEK_BACKUP_API_KEY", "bk"),
            mock.patch.object(config, "DEEPSEEK_BACKUP_MODEL", "small-model"),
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
        # 除了 key，还要把 base_url / model 也钉住：用例靠"URL 里有没有 deepseek"
        # 来区分主/备端点，而操作者可能把 .env 指向别家（比如 bigmodel），
        # 那时主端点会被当成备份、backup_calls 永远是 0。测试不该依赖本机 .env。
        with (
            mock.patch.object(config, "llm_ready", lambda: True),
            mock.patch.object(config, "DEEPSEEK_API_KEY", "test-key"),
            mock.patch.object(config, "DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
            mock.patch.object(config, "DEEPSEEK_MODEL", "deepseek-chat"),
            mock.patch.object(llm.httpx, "AsyncClient", lambda *a, **k: _Client(handler)),
        ):
            return asyncio.run(llm.chat_json("sys", "user", retries=0))

    def _with_backup(self):
        return (
            mock.patch.object(config, "BACKUP_READY", True),
            mock.patch.object(config, "DEEPSEEK_BACKUP_BASE_URL", "http://backup.test/v1"),
            mock.patch.object(config, "DEEPSEEK_BACKUP_API_KEY", "bk"),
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
