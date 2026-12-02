"""Bounded reading, cancellation, and summary-only cost regressions."""
import asyncio
import importlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import config
import executor
import llm
import sources
import trace as trace_module
from schema import Claim, Evidence, EvidenceLevel, Paper, PaperStatus

extract = importlib.import_module("tools.extract_claims")
fetch = importlib.import_module("tools.fetch_pdf")


def trace():
    return type("T", (), {"emit": lambda *a, **kw: None, "pause": AsyncMock(), "paused_s": 0})()


class ReadingWorkers(unittest.IsolatedAsyncioTestCase):
    def state(self):
        return executor.State(topic="test", mock=True, inject_fault=False,
            papers=[Paper(paper_id=str(i), title=f"Study {i}") for i in range(5)])

    async def test_two_workers_overlap_and_preserve_claim_order_and_usage(self):
        st = self.state()
        active, maximum = 0, 0
        first_pair = asyncio.Event()
        async def read(state, tr, paper, index):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            if maximum == 2:
                first_pair.set()
            await first_pair.wait()
            await asyncio.sleep(.015 if index == 0 else .001)
            llm._record_usage({"usage": {"prompt_tokens": 10}})
            state.claims[paper.paper_id] = [Claim(paper_id=paper.paper_id, claim_id=f"c{index}", text="Observation")]
            active -= 1
        with patch.object(config, "READ_CONCURRENCY", 2), patch.object(executor, "_first_pass_paper", read), llm.usage_scope() as bucket:
            await asyncio.wait_for(executor._read_papers(st, trace()), 1)
        self.assertEqual(maximum, 2)
        self.assertEqual([c.claim_id for c in st.all_claims()], [f"c{i}" for i in range(5)])
        self.assertEqual((bucket["calls"], bucket["prompt_tokens"]), (5, 50))

    async def test_cancel_joins_workers_and_does_not_start_queued_papers(self):
        st = self.state()
        started, stopped = set(), set()
        ready = asyncio.Event()
        async def read(state, tr, paper, index):
            started.add(index)
            if len(started) == 2:
                ready.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.add(index)
        with patch.object(config, "READ_CONCURRENCY", 2), patch.object(executor, "_first_pass_paper", read):
            task = asyncio.create_task(executor._read_papers(st, trace()))
            await asyncio.wait_for(ready.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(started, {0, 1})
        self.assertEqual(stopped, started)

    async def test_single_paper_failure_does_not_discard_other_work(self):
        st = self.state()
        completed = []
        async def read(state, tr, paper, index):
            if index == 1:
                raise ValueError("bad paper")
            completed.append(index)
        with patch.object(executor, "_first_pass_paper", read):
            await executor._read_papers(st, trace())
        self.assertEqual(completed, [0, 2, 3, 4])
        self.assertEqual(st.failures, 1)

    async def test_paused_run_does_not_start_queued_reading(self):
        st = self.state()
        st.hold = asyncio.Event()
        read = AsyncMock()
        with patch.object(executor, "_first_pass_paper", read):
            task = asyncio.create_task(executor._read_papers(st, trace()))
            await asyncio.sleep(.01)
            read.assert_not_awaited()
            st.hold.set()
            await task
        self.assertEqual(read.await_count, 5)

    async def test_duplicate_paper_ids_do_not_write_cache_concurrently(self):
        st = self.state()
        st.papers.append(st.papers[0].model_copy())
        with patch.object(executor, "_first_pass_paper", AsyncMock()) as read:
            await executor._read_papers(st, trace())
        self.assertEqual(read.await_count, 5)


class FulltextFastPaths(unittest.IsolatedAsyncioTestCase):
    async def test_overlapping_trace_pauses_are_counted_once(self):
        ready = asyncio.Event()
        count = 0
        async def sleep(seconds):
            nonlocal count
            count += 1
            if count == 2:
                ready.set()
            await ready.wait()
        with tempfile.TemporaryDirectory() as tmp, patch.object(trace_module, "RUNS_DIR", Path(tmp)):
            tr = trace_module.Trace("overlap")
            try:
                with patch.object(trace_module.time, "perf_counter", side_effect=[0, .5]), \
                     patch.object(trace_module.asyncio, "sleep", sleep):
                    await asyncio.gather(tr.pause(1), tr.pause(1))
                self.assertAlmostEqual(tr.paused_s, 1.5)
            finally:
                tr.close()

    async def test_summary_only_keeps_literal_clues_without_model_or_original_metrics(self):
        paper = Paper(paper_id="p", title="Study", status=PaperStatus.SUMMARY_ONLY,
                      abstract="We report 95.0 accuracy. This result requires further evaluation.")
        with patch.object(extract.llm, "chat_json", AsyncMock()) as model:
            field, claims, label = await extract.extract_claims(paper, [], from_abstract=True)
        model.assert_not_awaited()
        self.assertTrue(claims)
        self.assertTrue(all(c.level == EvidenceLevel.C and c.evidence.quote in paper.abstract for c in claims))
        self.assertFalse(field.metrics)
        self.assertEqual(field.supplement_status, "abstract_only")

    async def test_known_missing_fulltext_is_not_retried_by_critic(self):
        paper = Paper(paper_id="p", title="Study", status=PaperStatus.SUMMARY_ONLY)
        st = executor.State(topic="test", mock=False, inject_fault=False, papers=[paper])
        st.unrecoverable_fetch.add("p")
        with patch.object(executor, "fetch_pdf", AsyncMock()) as download:
            await executor._critic(st, trace())
        download.assert_not_awaited()
        self.assertEqual(st.retries, 0)

    async def test_missing_pdf_address_uses_open_version_once(self):
        paper = Paper(paper_id="10.1234/example", doi="10.1234/example", title="Study")
        client = type("Client", (), {"get": AsyncMock(return_value=type("R", (), {"status_code": 200, "content": b"%PDF" + b"x" * 21000})()),
                    "__aenter__": AsyncMock(), "__aexit__": AsyncMock()})()
        client.__aenter__.return_value = client
        with tempfile.TemporaryDirectory() as tmp, patch.object(config, "PDF_DIR", Path(tmp)), \
             patch.object(sources, "oa_pdf_for_doi", AsyncMock(return_value="https://example.org/open.pdf")) as lookup, \
             patch.object(fetch.httpx, "AsyncClient", return_value=client):
            await fetch.fetch_pdf(paper)
        lookup.assert_awaited_once_with("10.1234/example")
        self.assertEqual(paper.status, PaperStatus.FETCHED)
        self.assertEqual(paper.pdf_url, "https://example.org/open.pdf")
