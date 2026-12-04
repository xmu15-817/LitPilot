"""No paid requests: quota faults and real cancellation paths use local doubles."""
import asyncio
import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, patch

import config
import executor
import evaluation
import llm
import trace as trace_module
from schema import Claim, ExtractedField, Paper, PaperStatus, RunResult
from tools import run_eval


class Response:
    status_code = 402
    text = "do not expose upstream account details"

    def json(self):
        return {"error": {"code": "insufficient_quota"}}


class Client:
    calls = 0

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, *args, **kwargs):
        Client.calls += 1
        return Response()


class QuotaFailures(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        Client.calls = 0
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(config, "llm_ready", return_value=True))
        self.stack.enter_context(patch.object(llm, "targets", return_value=[
            {"name": "primary", "base_url": "http://primary.test", "api_key": "test", "model": "test"},
            {"name": "backup", "base_url": "http://backup.test", "api_key": "test", "model": "test"},
        ]))
        self.stack.enter_context(patch.object(llm.httpx, "AsyncClient", Client))

    async def test_json_402_does_not_retry_sleep_or_failover(self):
        with patch.object(llm.asyncio, "sleep", AsyncMock()) as sleep:
            with self.assertRaises(llm.QuotaError) as raised:
                await llm.chat_json("system", "user", retries=4)
            sleep.assert_not_awaited()
        self.assertEqual(Client.calls, 1)
        self.assertIn("402", str(raised.exception))
        self.assertNotIn("upstream account details", str(raised.exception))

    async def test_text_and_web_calls_fail_fast(self):
        for call in (llm.chat_text("system", []), llm.web_search("test")):
            with self.assertRaises(llm.QuotaError):
                await call
        self.assertEqual(Client.calls, 2)

    async def test_scope_blocks_later_calls_but_new_scope_can_retry(self):
        with llm.quota_scope() as quota:
            with self.assertRaises(llm.QuotaError):
                await llm.chat_json("system", "user")
            self.assertTrue(quota.stopped.is_set())
            with self.assertRaises(llm.QuotaError):
                await llm.chat_text("system", [])
            self.assertEqual(Client.calls, 1)
        with llm.quota_scope():
            with self.assertRaises(llm.QuotaError):
                await llm.chat_json("system", "user")
        self.assertEqual(Client.calls, 2)

    async def test_plain_rate_limit_is_distinct_from_quota_exhaustion(self):
        response = Response()
        response.status_code = 429
        with llm.quota_scope() as quota:
            with self.assertRaises(llm.QuotaError):
                llm._check_quota_response(response)
            self.assertIsNotNone(quota.error)
        response.json = lambda: {"error": {"code": "rate_limit_exceeded"}}
        with llm.quota_scope() as quota:
            llm._check_quota_response(response)
            self.assertIsNone(quota.error)


class PartialRecovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        for name in ("DATA_DIR", "RUNS_DIR", "PDF_DIR", "TEXT_DIR"):
            path = root / name
            path.mkdir()
            self.stack.enter_context(patch.object(config, name, path))
        self.stack.enter_context(patch.object(trace_module, "RUNS_DIR", config.RUNS_DIR))
        self.stack.enter_context(patch.object(executor.Trace, "pause", AsyncMock()))
        self.stack.enter_context(patch.object(executor.memory, "remember", return_value=[]))
        self.stack.enter_context(patch.object(executor.memory, "related", return_value=[]))

    async def read_then_wait(self, state, trace):
        paper = state.papers[0]
        paper.status = PaperStatus.FETCHED
        state.fields[paper.paper_id] = ExtractedField(paper_id=paper.paper_id, method="Preserved method")
        state.claims[paper.paper_id] = [Claim(paper_id=paper.paper_id, claim_id="saved", text="Preserved claim")]
        state.completed_papers.add(paper.paper_id)
        await asyncio.Event().wait()

    async def test_timeout_joins_workers_and_saves_actual_evidence(self):
        stopped = asyncio.Event()
        async def read(state, trace):
            try:
                await self.read_then_wait(state, trace)
            finally:
                stopped.set()
        with patch.object(executor, "_read_papers", read):
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(executor.execute("timeout", "test", mock=True,
                    inject_fault=False, seeds=[Paper(paper_id="one", title="One")]), .2)
        self.assertTrue(stopped.is_set())
        saved = RunResult.model_validate_json((config.RUNS_DIR / "timeout.json").read_text(encoding="utf-8"))
        self.assertEqual(len(saved.papers), 1)
        self.assertEqual(saved.fields[0].method, "Preserved method")
        self.assertEqual(saved.claims[0].text, "Preserved claim")
        self.assertEqual(saved.table[0].method, "Preserved method")
        self.assertTrue(saved.processing_progress["partial"])
        self.assertEqual(saved.processing_progress["completed_paper_ids"], ["one"])
        self.assertFalse(saved.execution_budget["enabled"])
        rescored = evaluation.score({"id": "timeout", "topic": "test"}, saved)
        self.assertFalse(rescored["pipeline_completed"])
        self.assertEqual(rescored["papers"], 1)

    async def test_quota_interrupts_even_when_tool_swallows_error(self):
        stopped = asyncio.Event()
        async def read(state, trace):
            state.fields[state.papers[0].paper_id] = ExtractedField(paper_id="one", method="Kept")
            try:
                try:
                    llm._check_quota_response(Response())
                except llm.LLMError:
                    await asyncio.Event().wait()
            finally:
                stopped.set()
        with patch.object(executor, "_read_papers", read):
            with self.assertRaises(llm.QuotaError):
                await asyncio.wait_for(executor.execute("quota", "test", mock=True,
                    inject_fault=False, seeds=[Paper(paper_id="one", title="One")]), 1)
        self.assertTrue(stopped.is_set())
        saved = json.loads((config.RUNS_DIR / "quota.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["fields"][0]["method"], "Kept")
        self.assertEqual(saved["processing_progress"]["interruption"], "quota_exhausted")

    async def test_eval_timeout_keeps_counts_without_passing_completion_or_controls(self):
        async def plan(*args, **kwargs):
            return {"steps": [], "queries": ["test"], "query_source": "test"}
        async def search(*args, **kwargs):
            return [Paper(paper_id="one", title="One")], "test"
        baseline = AsyncMock()
        with patch.object(executor.planner, "make_plan", plan), \
             patch.object(executor, "search_papers", search), \
             patch.object(executor, "_read_papers", self.read_then_wait), \
             patch.object(run_eval, "single_prompt", baseline):
            row = await run_eval.run_one({"id": "timeout", "topic": "test"}, mock=True,
                                         timeout=.2, controls=True, output=config.RUNS_DIR)
        full = row["full"]
        self.assertEqual((full["papers"], full["claims"]), (1, 1))
        self.assertEqual(full["error"], "TimeoutError")
        self.assertFalse(full["pipeline_completed"])
        self.assertTrue(full["partial_result"])
        self.assertFalse(full["usable_result"])
        baseline.assert_not_awaited()
        saved = json.loads((config.RUNS_DIR / f"{full['run_id']}.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["processing_progress"]["interruption"], "timeout")

    async def test_batch_quota_skips_waiting_tasks_and_keeps_failure_denominator(self):
        started = []
        async def execute(run_id, topic, **kwargs):
            started.append(topic)
            llm._check_quota_response(Response())
        tasks = [{"id": f"t{i}", "topic": f"topic {i}"} for i in range(3)]
        with patch.object(executor, "execute", execute):
            rows = await run_eval.run_batch(tasks, concurrency=1, output=config.RUNS_DIR)
        self.assertEqual(started, ["topic 0"])
        self.assertEqual(len(rows), 3)
        self.assertFalse(rows[0]["full"]["pipeline_completed"])
        self.assertTrue(all(row["full"].get("skipped") for row in rows[1:]))
        self.assertEqual(len(list(config.RUNS_DIR.glob("t*.json"))), 3)

    async def test_api_exposes_partial_result_as_interrupted_with_result_available(self):
        import app
        saved = RunResult(run_id="partial", topic="test", mock=True,
                          processing_progress={"partial": True, "message": "额度不足，已保留部分结果"})
        (config.RUNS_DIR / "partial.json").write_text(saved.model_dump_json(), encoding="utf-8")
        status = await app.run_status("partial")
        self.assertEqual(status["status"], "interrupted")
        self.assertTrue(status["has_result"])
        result = await app.result("partial")
        self.assertTrue(result["processing_progress"]["partial"])

    async def test_batch_quota_cancels_other_active_runs_and_preserves_each_snapshot(self):
        ready = asyncio.Event()
        started, stopped = set(), set()
        async def read(state, trace):
            started.add(state.topic)
            paper = state.papers[0]
            state.fields[paper.paper_id] = ExtractedField(paper_id=paper.paper_id, method="Saved")
            if len(started) == 2:
                ready.set()
            try:
                await ready.wait()
                if state.topic == "first":
                    llm._check_quota_response(Response())
                await asyncio.Event().wait()
            finally:
                stopped.add(state.topic)
        tasks = [{"id": name, "topic": name} for name in ("first", "second", "waiting")]
        original_execute = executor.execute
        async def seeded(run_id, topic, **kwargs):
            return await original_execute(run_id, topic, seeds=[Paper(paper_id=topic, title=topic)], **kwargs)
        with patch.object(executor, "execute", seeded), patch.object(executor, "_read_papers", read):
            rows = await asyncio.wait_for(run_eval.run_batch(tasks, mock=True, concurrency=2), 2)
        self.assertEqual(started, {"first", "second"})
        self.assertEqual(stopped, started)
        self.assertTrue(rows[2]["full"]["skipped"])
        for row in rows[:2]:
            self.assertTrue(row["full"]["partial_result"])
            self.assertEqual(row["full"]["papers"], 1)
            self.assertFalse(row["full"]["pipeline_completed"])

    async def test_web_quota_failure_finishes_with_partial_result_and_no_diagnostic_upload(self):
        import app
        async def read(state, trace):
            state.fields[state.papers[0].paper_id] = ExtractedField(paper_id=state.papers[0].paper_id, method="Saved")
            llm._check_quota_response(Response())
        with patch.dict(app.RUNS, {}, clear=True), \
             patch.object(app, "_budget_left", return_value=100), \
             patch.object(app, "_spend_one"), \
             patch.object(app.diag, "upload") as upload, \
             patch.object(executor, "_read_papers", read):
            created = await app._start_run(app.RunRequest(topic="test", mock=True, inject_fault=False,
                                                         seed=[app.SeedPaper(title="One", paper_id="one")]))
            run_id = created["run_id"]
            await asyncio.wait_for(app.RUNS[run_id]["task"], 2)
            self.assertTrue(app.RUNS[run_id]["done"])
            self.assertTrue((await app.run_status(run_id))["has_result"])
            events = trace_module.load_trace(run_id)
            self.assertEqual(events[-1]["node"], "done")
            self.assertEqual(events[-1]["detail"]["error"], "quota_exhausted")
            upload.assert_not_called()
