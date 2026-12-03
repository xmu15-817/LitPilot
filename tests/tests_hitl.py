"""人机协同闸门与权威度排序的测试。

两个都容易被"看起来对"骗过去：闸门写错会让运行永远挂着，权威度写错会
把预印本排到顶会前面——所以这里都测行为，不测实现细节。
"""

from __future__ import annotations

import asyncio
from uuid import uuid4
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.append(str(ROOT / ".packages"))

import executor  # noqa: E402
import hitl  # noqa: E402
import venues  # noqa: E402


class GateTest(unittest.TestCase):
    def test_answer_releases_waiting_run(self):
        async def go():
            task = asyncio.create_task(hitl.wait("run-x", {"queries": ["a"]}, timeout_s=5))
            await asyncio.sleep(0.01)
            self.assertTrue(hitl.has_pending("run-x"))
            self.assertTrue(hitl.answer("run-x", {"queries": ["b"]}))
            return await task

        self.assertEqual(asyncio.run(go()), {"queries": ["b"]})

    def test_timeout_returns_none(self):
        async def go():
            return await hitl.wait("run-y", {"queries": []}, timeout_s=0.05)

        self.assertIsNone(asyncio.run(go()))

    def test_answer_without_pending_is_false(self):
        self.assertFalse(hitl.answer("nobody", {"queries": ["a"]}))

    def test_double_answer_is_rejected(self):
        async def go():
            task = asyncio.create_task(hitl.wait("run-z", {}, timeout_s=5))
            await asyncio.sleep(0.01)
            first = hitl.answer("run-z", {"queries": ["a"]})
            second = hitl.answer("run-z", {"queries": ["b"]})
            await task
            return first, second

        self.assertEqual(asyncio.run(go()), (True, False))


class ExecutorGateTest(unittest.TestCase):
    def test_run_mode_waits_for_manual_confirmation_past_demo_timeout(self):
        run_id = f"hitl-manual-{uuid4().hex[:8]}"

        async def go():
            with patch.object(executor.hitl, "TIMEOUT_S", 0.02):
                task = asyncio.create_task(executor.execute(
                    run_id, "检索增强生成", mock=True, inject_fault=False,
                    confirm_queries=True, limit=1))
                try:
                    for _ in range(500):
                        if hitl.has_pending(run_id):
                            break
                        await asyncio.sleep(0.01)
                    self.assertTrue(hitl.has_pending(run_id))
                    await asyncio.sleep(0.1)
                    self.assertFalse(task.done())
                    self.assertTrue(hitl.answer(run_id, {"queries": ["retrieval augmented generation"]}))
                    await task
                finally:
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)

        asyncio.run(go())
        events = __import__("trace").load_trace(run_id)
        gate = next(e for e in events if e.get("detail", {}).get("gate") == "queries")
        self.assertIsNone(gate["detail"]["timeout_s"])
        self.assertFalse(any(e.get("detail", {}).get("automatic") for e in events))
        resumed = next(e for e in events if e.get("detail", {}).get("gate_resolved") == "queries")
        self.assertGreaterEqual(resumed["detail"]["waited_s"], 0.1)

    def test_confirmed_queries_replace_plan(self):
        run_id = f"hitl-yes-{uuid4().hex[:8]}"

        async def go():
            task = asyncio.create_task(
                executor.execute(run_id, "检索增强生成", mock=True, inject_fault=False,
                                 confirm_queries=True)
            )
            for _ in range(200):
                if hitl.has_pending(run_id):
                    break
                await asyncio.sleep(0.01)
            hitl.answer(run_id, {"queries": ["custom query one", "custom query two"]})
            result = await task
            return result

        result = asyncio.run(go())
        events = [e for e in __import__("trace").load_trace(run_id)]
        gate = [e for e in events if e.get("detail", {}).get("gate") == "queries"]
        self.assertTrue(gate, "闸门事件没有写进 trace")
        ok = [e for e in events if "按你的修改更新" in e.get("title", "")]
        self.assertTrue(ok, "确认后的检索词没有回写进 trace")
        self.assertEqual(ok[0]["detail"]["queries"], ["custom query one", "custom query two"])
        # 检索事件用的是改过的词，而不是 planner 原来那三条
        # The topic-map exploration is also a search event; validate the actual
        # post-gate search rather than relying on its position in the trace.
        search = [e for e in events if e.get("node") == "search" and e.get("tool") == "search_papers"][0]
        self.assertEqual(search["detail"]["queries"], ["custom query one", "custom query two"])
        self.assertTrue(result.papers is not None)

    def test_timeout_continues_with_plan(self):
        run_id = f"hitl-timeout-{uuid4().hex[:8]}"

        async def go():
            with patch.object(executor.hitl, "TIMEOUT_S", 0.1):
                return await executor.execute(run_id, "检索增强生成", mock=True,
                                              inject_fault=True, confirm_queries=True)

        asyncio.run(go())
        events = __import__("trace").load_trace(run_id)
        self.assertTrue(any("没等到确认" in e.get("title", "") for e in events))
        self.assertFalse(any("按你的修改更新" in e.get("title", "") for e in events))
        automatic = [e for e in events if e.get("detail", {}).get("automatic")]
        self.assertTrue(automatic)
        gate = next(e for e in events if e.get("detail", {}).get("gate") == "queries")
        self.assertEqual(automatic[-1]["detail"]["direction"], gate["detail"]["directions"][0])


class AuthorityTest(unittest.TestCase):
    def _item(self, **kw):
        base = {"title": "T", "venue": "NeurIPS", "year": 2024, "pdf_url": "x.pdf"}
        base.update(kw)
        venues.annotate(base)
        return base

    def test_top_venue_with_citations_scores_high(self):
        item = self._item(cited_by=1200)
        self.assertGreaterEqual(item["authority"], 70)
        self.assertIn("CCF-A", item["authority_why"])
        self.assertIn("被引", item["authority_why"])

    def test_preprint_scores_low(self):
        item = {"title": "T", "venue": "arXiv", "year": 2024, "pdf_url": ""}
        venues.annotate(item)
        self.assertLess(item["authority"], 20)

    def test_old_paper_without_venue_loses_on_recency(self):
        new = self._item(year=2025, venue="arXiv", pdf_url="x")
        old = self._item(year=2014, venue="arXiv", pdf_url="x")
        self.assertGreater(new["authority"], old["authority"])

    def test_authority_is_bounded(self):
        item = self._item(cited_by=10**9)
        self.assertLessEqual(item["authority"], 100)
        self.assertGreaterEqual(item["authority"], 0)


class RouteTest(unittest.TestCase):
    def test_answer_route_is_registered(self):
        import app

        paths = [getattr(r, "path", "") for r in app.app.routes]
        self.assertIn("/api/runs/{run_id}/answer", paths)


if __name__ == "__main__":
    unittest.main()
