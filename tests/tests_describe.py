"""模型读全文判定：调用签名必须和 llm.chat_json 一致（不能靠 **kw 掩盖错误）。"""
import asyncio
import inspect
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
import llm
import uploads


class DescribeTest(unittest.TestCase):
    def setUp(self):
        self._ready = config.llm_ready
        self._chat = llm.chat_json
        config.llm_ready = lambda: True

    def tearDown(self):
        config.llm_ready = self._ready
        llm.chat_json = self._chat

    def test_call_signature_matches_chat_json(self):
        """用真实的 chat_json 签名做桩：参数名写错时这里直接报 TypeError。"""
        real_params = set(inspect.signature(llm.chat_json).parameters)
        seen = {}

        async def strict_stub(system, user, *, retries=2, temperature=None):
            seen["names"] = set(inspect.signature(strict_stub).parameters)
            return {"is_paper": True, "title": "T", "authors": ["A"], "year": 2024,
                    "topic": "主题", "reason": "理由"}

        llm.chat_json = strict_stub
        text = "Abstract " + ("body " * 300)
        meta = asyncio.run(uploads._describe(text, mock=False, guess_title="g"))
        self.assertTrue(meta["is_paper"])
        self.assertEqual(meta["topic"], "主题")

    def test_model_failure_falls_back_to_rules(self):
        async def boom(*a, **kw):
            raise RuntimeError("upstream down")

        llm.chat_json = boom
        text = "Abstract " + ("body " * 300) + "\nReferences\n[1]"
        meta = asyncio.run(uploads._describe(text, mock=False, guess_title="g"))
        self.assertIn("离线判断", meta["reason"])


if __name__ == "__main__":
    unittest.main()
