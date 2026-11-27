"""接口层的几条命脉：跑一轮 → 拿结果 → 取消。

这些是"产品能不能用"的判断依据，光断言"路由存在"证明不了任何事。
"""
from __future__ import annotations

import time
import unittest
from unittest import mock

from fastapi.testclient import TestClient

import trace


async def _no_pause(self, seconds: float = 0.0) -> None:  # 演示用的停顿在测试里没有意义
    return None


class RunLifecycle(unittest.TestCase):
    def test_mock_run_reaches_result_and_trace(self):
        """POST /api/runs → 轮询 result → 拿到对比表；trace 里有 done。"""
        import app

        with TestClient(app.app) as client, mock.patch.object(trace.Trace, "pause", _no_pause):
            r = client.post("/api/runs", json={"topic": "graph neural networks", "mock": True})
            self.assertEqual(r.status_code, 200, r.text)
            run_id = r.json()["run_id"]

            data = {"status": "running"}
            for _ in range(100):
                res = client.get(f"/api/runs/{run_id}/result")
                self.assertIn(res.status_code, (200,), res.text)
                data = res.json()
                if data.get("status") == "done":
                    break
                time.sleep(0.2)

            self.assertEqual(data["status"], "done", "一轮 mock 运行应该在几秒内跑完")
            self.assertTrue(data["table"], "结果里应该有对比表")
            events = client.get(f"/api/runs/{run_id}/trace").json()["events"]
            self.assertTrue(any(e["node"] == "done" for e in events))

    def test_cancel_stops_the_run_and_leaves_a_trace(self):
        """取消不是"悄悄消失"：trace 末尾要留一行，说明这轮是被谁停的。"""
        import app

        with TestClient(app.app) as client:
            r = client.post("/api/runs", json={"topic": "cancellation probe", "mock": True})
            self.assertEqual(r.status_code, 200, r.text)
            run_id = r.json()["run_id"]

            # 等它真的开始跑，否则取消可能打在任务还没启动之前
            for _ in range(100):
                events = client.get(f"/api/runs/{run_id}/trace").json()["events"]
                if len(events) >= 2:
                    break
                time.sleep(0.1)

            c = client.post(f"/api/runs/{run_id}/cancel")
            self.assertEqual(c.status_code, 200, c.text)

            events = []
            for _ in range(100):
                events = client.get(f"/api/runs/{run_id}/trace").json()["events"]
                if any(e["node"] == "done" for e in events):
                    break
                time.sleep(0.1)
            self.assertTrue(any(e["node"] == "done" for e in events), "取消后应有关闭事件")
            self.assertTrue(any("取消" in (e.get("title") or "") for e in events),
                            "trace 里应写明是被取消的")

            # 已经结束的 run 再取消一次：409，而不是静默成功
            self.assertEqual(client.post(f"/api/runs/{run_id}/cancel").status_code, 409)


if __name__ == "__main__":
    unittest.main(verbosity=2)
