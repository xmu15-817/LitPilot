"""在线问AI：上下文拼装与接口边界。"""
from __future__ import annotations

import unittest
from unittest import mock

from fastapi.testclient import TestClient

import chat


class ChatContext(unittest.TestCase):
    def test_no_contexts_gives_empty_text(self):
        text, used = chat.build_context([])
        self.assertEqual(text, "")
        self.assertEqual(used, [])

    def test_system_prompt_carries_brief_and_context(self):
        text, used = chat.build_context([{
            "module": "找论文", "title": "RAG 调研", "topic": "retrieval",
            "note": "《Adaptive Semantic Chunking》",
        }])
        self.assertIn("Adaptive Semantic Chunking", text)
        self.assertEqual(used, ["RAG 调研"])
        system = chat.system_prompt(text)
        self.assertIn("三个功能区", system, "前置文档必须包含功能区说明")
        self.assertIn("Adaptive Semantic Chunking", system)
        # 没有上下文时也要给出产品说明，只是明说没有附带会话
        self.assertIn("没有选任何会话", chat.system_prompt(""))

    def test_missing_run_file_does_not_break_the_chat(self):
        text, used = chat.build_context([{
            "module": "写综述", "title": "跑过一轮", "runIds": ["20260101-000000-dead"],
        }])
        self.assertIn("跳过", text)
        self.assertEqual(used, ["跑过一轮"])


class ChatApi(unittest.TestCase):
    def test_offline_mode_refuses_with_a_readable_reason(self):
        import app

        with mock.patch("config.llm_ready", return_value=False):
            with TestClient(app.app) as client:
                r = client.post("/api/chat", json={"messages": [{"role": "user", "content": "怎么用？"}]})
                self.assertEqual(r.status_code, 400)
                self.assertIn("需要模型", r.json()["detail"])

    def test_empty_message_is_rejected(self):
        import app

        with mock.patch("config.llm_ready", return_value=True):
            with TestClient(app.app) as client:
                r = client.post("/api/chat", json={"messages": []})
                self.assertEqual(r.status_code, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
