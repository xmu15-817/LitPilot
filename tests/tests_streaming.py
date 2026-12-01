"""Streaming, shared requests, restart recovery and request-local timings."""
import asyncio
from contextlib import ExitStack
from datetime import date
import importlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

import app
import config
import finder
import perf
import search_jobs
import sources
from schema import Paper
from tools.base import ToolError


def item():
    return {"paper_id": "paper-1", "title": "Neural retrieval methods", "year": 2025,
            "authors": [], "venue": "", "abstract": "neural retrieval", "doi": "",
            "pdf_url": "", "url": "", "score": 0.8, "why": "test",
            "source": "Crossref", "sources": ["Crossref"]}


class StreamingFinder(unittest.IsolatedAsyncioTestCase):
    async def test_fast_source_is_published_while_slow_source_is_still_running(self):
        release, delivered = asyncio.Event(), asyncio.Event()
        events = []

        async def slow(*args):
            await release.wait()
            return [], None

        def progress(event):
            events.append(event)
            if event["type"] == "source" and event["source"] == "Crossref" and event["items"]:
                delivered.set()

        with ExitStack() as stack:
            stack.enter_context(patch.object(config, "llm_ready", return_value=False))
            stack.enter_context(patch.object(finder, "_cache_get", return_value=None))
            stack.enter_context(patch.object(finder, "_cache_put"))
            stack.enter_context(patch.object(finder, "_search_arxiv", slow))
            stack.enter_context(patch.object(finder, "_crossref", AsyncMock(return_value=[item()])))
            for name in ("openalex_search", "s2_search", "doaj_search", "europepmc_search", "pubmed_search"):
                stack.enter_context(patch.object(sources, name, AsyncMock(return_value=([], None))))
            task = asyncio.create_task(finder.find("neural retrieval", on_event=progress))
            try:
                await asyncio.wait_for(delivered.wait(), 1)
                self.assertFalse(task.done(), "fast results must not wait for arXiv")
            finally:
                release.set()
                result = await task
        self.assertEqual(len(result["items"]), 1)
        stages = {t["stage"] for t in result["timings"]}
        self.assertTrue({"translation", "database", "rerank"}.issubset(stages))
        self.assertTrue(all(t["seconds"] >= 0 for t in result["timings"]))


class SharedJobs(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        search_jobs.JOBS.clear()

    async def asyncTearDown(self):
        tasks = [job.task for job in search_jobs.JOBS.values() if not job.task.done()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        search_jobs.JOBS.clear()

    async def test_same_query_shares_one_task_and_client_cancellation_does_not_cancel_it(self):
        release, started = asyncio.Event(), asyncio.Event()

        async def find(*args, **kwargs):
            started.set()
            await release.wait()
            return {"items": [item()], "timings": []}

        with patch.object(finder, "find", AsyncMock(side_effect=find)) as call:
            first = search_jobs.start("  Neural  Retrieval ", 20, False)
            second = search_jobs.start("neural retrieval", 20, False)
            self.assertIs(first, second)
            waiter = asyncio.create_task(search_jobs.find("neural retrieval", limit=20))
            await started.wait()
            waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter
            self.assertFalse(first.task.cancelled())
            release.set()
            await first.task
            self.assertEqual(first.status, "done")
            self.assertEqual(call.await_count, 1)

    async def test_stream_disconnect_and_reconnect_replays_only_new_snapshots(self):
        release = asyncio.Event()

        async def find(query, *, on_event, **kwargs):
            on_event({"type": "source", "source": "OpenAlex", "items": [item()], "error": ""})
            await release.wait()
            return {"items": [item()], "timings": []}

        with patch.object(finder, "find", find):
            job = search_jobs.start("neural retrieval")
            await asyncio.sleep(0)
            stream = search_jobs.events(job)
            first = await anext(stream)
            self.assertEqual(first["status"], "running")
            self.assertEqual(len(first["items"]), 1)
            await stream.aclose()
            self.assertEqual(len(job.subscribers), 0)
            release.set()
            await job.task
            replayed = [event async for event in search_jobs.events(job, first["cursor"]) if event]
        self.assertEqual(len(replayed), 1)
        self.assertEqual(replayed[0]["status"], "done")
        self.assertGreater(replayed[0]["cursor"], first["cursor"])

    async def test_two_subscribers_receive_same_result(self):
        with patch.object(finder, "find", AsyncMock(return_value={"items": [item()], "timings": []})):
            job = search_jobs.start("neural retrieval")
            await job.task
            a = [e async for e in search_jobs.events(job)]
            b = [e async for e in search_jobs.events(job)]
        self.assertEqual(a, b)
        a[-1]["items"].clear()
        self.assertEqual(len(job.snapshot()["items"]), 1)

    async def test_failed_request_can_be_retried_and_keeps_partial_results(self):
        async def fail(query, *, on_event, **kwargs):
            on_event({"type": "source", "source": "OpenAlex", "items": [item()], "error": ""})
            raise ToolError("find", "test failure")

        with patch.object(finder, "find", fail):
            job = search_jobs.start("neural retrieval")
            await job.task
            self.assertEqual(job.status, "failed")
            self.assertEqual(len(job.snapshot()["items"]), 1)
            retry = search_jobs.start("neural retrieval")
            self.assertNotEqual(retry.id, job.id)
            await retry.task

    async def test_different_options_are_not_deduplicated(self):
        with patch.object(finder, "find", AsyncMock(return_value={"items": [], "timings": []})):
            jobs = [search_jobs.start("neural retrieval", n, mock) for n, mock in [(10, False), (20, False), (10, True)]]
            self.assertEqual(len({job.id for job in jobs}), 3)
            await asyncio.gather(*(j.task for j in jobs))


class RunRecovery(unittest.TestCase):
    def test_running_done_cancelled_failed_and_orphaned_trace(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(config, "RUNS_DIR", Path(tmp)), \
             patch.dict(app.RUNS, {}, clear=True), TestClient(app.app) as client:
            app.RUNS["active"] = {"done": False}
            self.assertEqual(client.get("/api/runs/active/status").json()["status"], "running")
            (Path(tmp) / "complete.json").write_text("{}")
            self.assertEqual(client.get("/api/runs/complete/status").json()["status"], "done")
            for run_id, event, expected in [
                ("orphan", {"seq": 1, "node": "search"}, "interrupted"),
                ("cancel", {"node": "done", "detail": {"cancelled": True}}, "cancelled"),
                ("failed", {"node": "done", "status": "error", "title": "failed"}, "failed"),
            ]:
                (Path(tmp) / f"{run_id}.jsonl").write_text(json.dumps(event) + "\n")
                response = client.get(f"/api/runs/{run_id}/status")
                self.assertEqual(response.json()["status"], expected)
            self.assertEqual(client.get("/api/runs/missing/status").status_code, 404)

    def test_sse_resumes_after_last_event_id(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(config, "RUNS_DIR", Path(tmp)), TestClient(app.app) as client:
            events = [{"seq": i, "node": "search", "title": str(i)} for i in range(1, 4)]
            (Path(tmp) / "replay.jsonl").write_text("\n".join(json.dumps(e) for e in events))
            response = client.get("/api/runs/replay/stream", headers={"Last-Event-ID": "2"})
            self.assertNotIn("id: 1\n", response.text)
            self.assertNotIn("id: 2\n", response.text)
            self.assertIn("id: 3\n", response.text)
            self.assertIn("event: end", response.text)

    def test_task_api_reuses_job_and_returns_terminal_snapshot(self):
        search_jobs.JOBS.clear()
        with TestClient(app.app) as client:
            a = client.post("/api/find/tasks", json={"query": "neural retrieval", "mock": True}).json()
            b = client.post("/api/find/tasks", json={"query": "neural retrieval", "mock": True}).json()
            self.assertEqual(a["task_id"], b["task_id"])
            with client.stream("GET", f"/api/find/tasks/{a['task_id']}/stream") as stream:
                text = stream.read().decode()
            self.assertIn('"status": "done"', text)
            final = client.get(f"/api/find/tasks/{a['task_id']}").json()
            self.assertEqual(final["status"], "done")
            self.assertTrue(final["items"])
            self.assertEqual(client.get("/api/find/tasks/absent").status_code, 404)
        search_jobs.JOBS.clear()


class StageTimings(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_scopes_do_not_mix_timings(self):
        async def work(label):
            with perf.scope() as recorder:
                await perf.measured("database", asyncio.sleep(0), source=label)
                return recorder.records
        first, second = await asyncio.gather(work("first"), work("second"))
        self.assertEqual([t["source"] for t in first], ["first"])
        self.assertEqual([t["source"] for t in second], ["second"])

    async def test_download_failure_is_recorded(self):
        fetch = importlib.import_module("tools.fetch_pdf")
        with perf.scope() as recorder:
            with self.assertRaises(ToolError):
                await fetch.fetch_pdf(Paper(paper_id="paper", title="Test"), fault=True)
        self.assertEqual(recorder.records[0]["stage"], "download")
        self.assertEqual(recorder.records[0]["status"], "error")

    async def test_review_sources_launch_together_and_record_each_duration(self):
        search = importlib.import_module("tools.search_papers")
        started, ready = set(), asyncio.Event()
        paper = Paper(paper_id="test", title="HotpotQA", year=date.today().year)
        def provider(name, result):
            async def call(*args, **kwargs):
                started.add(name)
                if len(started) == 4:
                    ready.set()
                await ready.wait()
                return result
            return call
        with tempfile.TemporaryDirectory() as tmp, patch.object(config, "SEARCH_DIR", Path(tmp)), \
             patch.object(config, "llm_ready", return_value=True), \
             patch.object(search, "_query_arxiv", provider("arxiv", [paper])), \
             patch.object(sources, "openalex_search", provider("oa", ([], None))), \
             patch.object(sources, "europepmc_search", provider("pmc", ([], None))), \
             patch.object(search, "_web_discovered", provider("web", ([], ""))), perf.scope() as recorder:
            await asyncio.wait_for(search.search_papers(["HotpotQA"]), 1)
        timings = [r for r in recorder.records if r["stage"] != "screening"]
        self.assertEqual(len(timings), 4)
        self.assertEqual({t["stage"] for t in timings}, {"database", "web_search"})
        self.assertEqual(recorder.records[-1]["stage"], "screening")


if __name__ == "__main__":
    unittest.main()
