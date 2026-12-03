import asyncio
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import config
import executor
from schema import ExtractedField, Paper, PaperStatus


class ExecutionBudget(unittest.IsolatedAsyncioTestCase):
    async def test_larger_custom_budget_also_relaxes_stage_timeouts(self):
        state = executor.State(topic="test", mock=True, inject_fault=False, time_budget_s=450)
        result = await executor._budget_call(state, MagicMock(), "extract", "custom",
                                             asyncio.sleep(.08, result="finished"), .06, reserve=0)
        self.assertEqual(result, "finished")
        self.assertFalse(state.budget_limits)

    async def test_user_pause_does_not_exhaust_the_stage_budget(self):
        hold = asyncio.Event()
        hold.set()
        state = executor.State(topic="test", mock=True, inject_fault=False, hold=hold)
        async def work():
            hold.clear()
            await asyncio.sleep(.3)
            hold.set()
            await asyncio.sleep(.01)
            return "finished"
        result = await executor._budget_call(state, MagicMock(), "extract", "paused", work(), .1, reserve=0)
        self.assertEqual(result, "finished")
        self.assertFalse(state.budget_limits)

    async def test_expired_call_cancels_and_joins_the_worker(self):
        stopped = asyncio.Event()
        async def slow():
            try:
                await asyncio.sleep(10)
            finally:
                stopped.set()
        state = executor.State(topic="test", mock=True, inject_fault=False,
                               deadline=time.monotonic()+1)
        with self.assertRaises(executor.ToolError):
            await executor._budget_call(state, MagicMock(), "extract", "slow", slow(), .02, reserve=0)
        self.assertTrue(stopped.is_set())
        self.assertEqual(state.budget_limits, ["slow"])

    async def test_user_cancellation_propagates_and_stops_the_worker(self):
        stopped = asyncio.Event()
        async def slow():
            try:
                await asyncio.sleep(10)
            finally:
                stopped.set()
        state = executor.State(topic="test", mock=True, inject_fault=False)
        task = asyncio.create_task(executor._budget_call(state, MagicMock(), "extract", "slow", slow(), 5, reserve=0))
        await asyncio.sleep(.01)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(stopped.is_set())
        self.assertFalse(state.budget_limits)

    async def test_partial_result_is_saved_with_completed_fields(self):
        with tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
            for name in ("DATA_DIR", "RUNS_DIR", "PDF_DIR", "TEXT_DIR"):
                path = Path(folder)/name
                path.mkdir()
                stack.enter_context(patch.object(config, name, path))
            stack.enter_context(patch.object(config, "REVIEW_TIME_BUDGET_S", 20.1))
            stack.enter_context(patch.object(executor.Trace, "pause", AsyncMock()))
            stack.enter_context(patch.object(executor.memory, "remember", return_value=[]))
            stack.enter_context(patch.object(executor.memory, "related", return_value=[]))
            async def read(state, trace, paper, index):
                if index == 0:
                    paper.status = PaperStatus.FETCHED
                    state.fields[paper.paper_id] = ExtractedField(paper_id=paper.paper_id, method="Saved method")
                    state.claims[paper.paper_id] = []
                else:
                    await asyncio.sleep(10)
            stack.enter_context(patch.object(executor, "_first_pass_paper", read))
            result = await executor.execute("bounded-run", "test", mock=True, inject_fault=False,
                seeds=[Paper(paper_id="first", title="First"), Paper(paper_id="slow", title="Slow")],
                enable_critic=False)
            self.assertTrue(result.execution_budget["partial"])
            self.assertEqual(result.recovery["category"], "time_budget")
            self.assertEqual(result.fields[0].method, "Saved method")
            self.assertIn("时间预算", result.judgement.gaps[0])
            self.assertTrue((config.RUNS_DIR/"bounded-run.json").exists())
            self.assertEqual(len(result.papers), 2)
