"""检索调度回归：模拟慢源，无网络或 Key，不等待真实的几十秒超时。"""
import asyncio
from contextlib import ExitStack
import unittest
from unittest.mock import AsyncMock, patch

import config
import finder
import rerank


def item(n=1):
    return {"paper_id": str(n), "title": f"Neural retrieval methods {n}",
            "abstract": "neural retrieval", "year": 2025, "authors": [],
            "venue": "", "doi": "", "pdf_url": "", "url": "",
            "source": "OpenAlex", "sources": ["OpenAlex"], "score": 0.8, "why": "test"}


class SearchLatency(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(config, "FIND_SOURCE_TIMEOUT_S", 0.06))
        self.stack.enter_context(patch.object(config, "FIND_LLM_TIMEOUT_S", 0.02))
        self.stack.enter_context(patch.object(config, "FIND_EXTRA_TIMEOUT_S", 0.02))
        self.stack.enter_context(patch.object(config, "llm_ready", return_value=False))
        self.stack.enter_context(patch.object(finder, "_cache_get", return_value=None))
        self.cache_put = self.stack.enter_context(patch.object(finder, "_cache_put"))
        self.stack.enter_context(patch.object(finder, "_search_arxiv", AsyncMock(return_value=([], None))))
        self.stack.enter_context(patch.object(finder, "_crossref", AsyncMock(return_value=[])))
        for name in ("openalex_search", "s2_search", "doaj_search", "europepmc_search", "pubmed_search"):
            self.stack.enter_context(patch.object(finder.sources, name, AsyncMock(return_value=([], None))))

    async def test_slow_source_is_cancelled_and_fast_results_survive(self):
        cancelled = asyncio.Event()

        async def slow(*args):
            try:
                await asyncio.sleep(10)
            finally:
                cancelled.set()

        with patch.object(finder, "_search_arxiv", slow), patch.object(
            finder.sources, "openalex_search", AsyncMock(return_value=([item()], None))
        ):
            result = await asyncio.wait_for(finder.find("neural retrieval"), 0.8)
        self.assertTrue(cancelled.is_set())
        self.assertEqual(result["items"][0]["paper_id"], "1")
        self.assertTrue(any("arXiv" in n and "秒" in n for n in result["notes"]))

    async def test_unexpected_source_failure_does_not_discard_results(self):
        with patch.object(finder.sources, "s2_search", AsyncMock(side_effect=RuntimeError("down"))), \
             patch.object(finder, "_crossref", AsyncMock(return_value=[item()])):
            result = await finder.find("neural retrieval")
        self.assertEqual(len(result["items"]), 1)
        self.assertTrue(any("RuntimeError" in n for n in result["notes"]))

    async def test_model_expansion_starts_before_primary_search_finishes(self):
        expanded = asyncio.Event()

        async def primary(*args):
            await expanded.wait()
            return [item()], None

        async def variants(*args, **kwargs):
            expanded.set()
            return []

        with patch.object(config, "llm_ready", return_value=True), \
             patch.object(finder, "_llm_variants", variants), \
             patch.object(finder.sources, "openalex_search", primary):
            result = await asyncio.wait_for(finder.find("neural retrieval"), 0.8)
        self.assertEqual(len(result["items"]), 1)
        self.assertFalse(any("已跳过" in n for n in result["notes"]))

    async def test_expansion_keeps_fast_candidates_when_another_source_hangs(self):
        async def slow(*args):
            await asyncio.sleep(10)

        with patch.object(config, "llm_ready", return_value=True), \
             patch.object(finder, "_llm_variants", AsyncMock(return_value=["expanded query"])), \
             patch.object(finder.sources, "openalex_search", AsyncMock(return_value=([item()], None))), \
             patch.object(finder.sources, "europepmc_search", slow):
            extras, notes = await asyncio.wait_for(finder._expanded_search("topic", 10), 0.8)
        self.assertEqual(len(extras), 1)
        self.assertTrue(any("未完成" in n for n in notes))

    async def test_broad_retries_run_together(self):
        started = set()
        all_started = asyncio.Event()

        def retry(name):
            async def search(query, limit):
                if len(query.split()) == 4:
                    return [], None
                started.add(name)
                if len(started) == 3:
                    all_started.set()
                await all_started.wait()
                return [], None
            return search

        matching = [{**item(i), "title": f"Neural retrieval query expansion study {i}"} for i in range(5)]
        with patch.object(finder, "_crossref", AsyncMock(return_value=matching)), \
             patch.object(finder, "_search_arxiv", retry("arxiv")), \
             patch.object(finder.sources, "openalex_search", retry("oa")), \
             patch.object(finder.sources, "s2_search", retry("s2")):
            result = await asyncio.wait_for(finder.find("neural retrieval query expansion"), 0.8)
        self.assertTrue(all_started.is_set())
        self.assertFalse(any("放宽检索未完成" in n for n in result["notes"]))

    async def test_translation_timeout_falls_back_to_original_query(self):
        async def slow(*args, **kwargs):
            await asyncio.sleep(10)

        with patch.object(config, "llm_ready", return_value=True), patch.object(finder.llm, "chat_json", slow):
            query, note = await asyncio.wait_for(finder._english_query("检索增强", mock=False), 0.8)
        self.assertEqual(query, "检索增强")
        self.assertIn("超时", note)

    async def test_rerank_timeout_returns_bm25_order(self):
        async def slow(*args, **kwargs):
            await asyncio.sleep(10)

        items = [item(i) for i in range(4)]
        expected = [items[i]["paper_id"] for i, _ in rerank.bm25_order("neural retrieval", items)]
        with patch.object(config, "llm_ready", return_value=True), patch.object(rerank.llm, "chat_json", slow):
            ranked, method, note = await asyncio.wait_for(rerank.rerank("neural retrieval", items), 0.8)
        self.assertEqual(method, "bm25")
        self.assertEqual([i["paper_id"] for i in ranked], expected)
        self.assertIn("TimeoutError", note)

    async def test_caller_cancellation_propagates_to_source(self):
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def slow():
            started.set()
            try:
                await asyncio.sleep(10)
            finally:
                stopped.set()

        task = asyncio.create_task(finder._source_result(slow()))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(stopped.is_set())

    async def test_exact_id_skips_translation_and_bounds_enrichment(self):
        async def slow(*args):
            await asyncio.sleep(10)

        translation = AsyncMock(side_effect=AssertionError("精确编号不需要翻译"))
        with patch.object(finder, "_english_query", translation), \
             patch.object(finder, "_arxiv_by_id", AsyncMock(return_value=[item()])), \
             patch.object(finder.sources, "openalex_search", slow):
            result = await asyncio.wait_for(finder.find("2005.11401"), 0.8)
        translation.assert_not_called()
        self.assertEqual(len(result["items"]), 1)


if __name__ == "__main__":
    unittest.main()
