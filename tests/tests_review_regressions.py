"""诊断包 20261201-002122-836f：DOI 路径与综述检索超时回归。"""
import asyncio
from contextlib import ExitStack
from datetime import date
import importlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import config
import httpx
import sources
from schema import Paper, PaperStatus
from tools.base import ToolError, paper_cache_name

parse = importlib.import_module("tools.parse_sections")
fetch = importlib.import_module("tools.fetch_pdf")
search = importlib.import_module("tools.search_papers")
DOI = "10.18653/v1/2022.naacl-srw.23"
BODY = "Introduction\n" + "Evidence from experiments. " * 40


class PaperCache(unittest.IsolatedAsyncioTestCase):
    async def test_diagnostic_doi_can_be_parsed_and_read_by_verifier(self):
        import verifier

        with tempfile.TemporaryDirectory() as tmp, patch.object(config, "TEXT_DIR", Path(tmp) / "text"), \
             patch.object(parse, "_read_pages", return_value=[BODY]):
            paper = Paper(paper_id=DOI, title="Test", status=PaperStatus.FETCHED, pdf_path="test.pdf")
            parsed = await parse.parse_sections(paper)
            self.assertGreater(parsed["chars"], 500)
            cached = list(config.TEXT_DIR.iterdir())
            self.assertEqual(len(cached), 1)
            self.assertTrue(cached[0].is_file())
            with patch.object(verifier, "fetch_pdf", AsyncMock(side_effect=AssertionError("应命中文本缓存"))):
                text = await verifier._source_text_by_paper(paper)
            self.assertIn("[[page 1]]", text)
            self.assertIn("Evidence from experiments", text)
            self.assertEqual(paper.paper_id, DOI)

    def test_paths_and_windows_reserved_names_are_single_safe_components(self):
        ids = [DOI, "../outside", "..\\outside", "C:\\tmp\\file", "CON", "nul.txt", "ends."]
        for pid in ids:
            with self.subTest(pid=pid):
                name = paper_cache_name(pid)
                self.assertTrue(name.startswith("paper-"))
                self.assertEqual(Path(name).name, name)
                self.assertNotIn("/", name)
                self.assertNotIn("\\", name)
        self.assertEqual(paper_cache_name("2005.11401"), "2005.11401")
        self.assertNotEqual(paper_cache_name("10.1/a/b"), paper_cache_name("10.1/a_b"))

    async def test_text_cache_write_failure_uses_tool_error(self):
        paper = Paper(paper_id=DOI, title="Test", status=PaperStatus.FETCHED)
        with tempfile.TemporaryDirectory() as tmp, patch.object(config, "TEXT_DIR", Path(tmp)), \
             patch.object(parse, "_read_pages", return_value=[BODY]), \
             patch.object(Path, "open", side_effect=PermissionError("read only")):
            with self.assertRaises(ToolError) as ctx:
                await parse.parse_sections(paper)
        self.assertIn("缓存写入失败", ctx.exception.reason)

    async def test_doi_pdf_download_and_cache_use_same_safe_name(self):
        body = b"%PDF" + b"x" * fetch.MIN_PDF_BYTES
        client = AsyncMock()
        client.__aenter__.return_value = client
        client.get.return_value = httpx.Response(200, content=body)
        with tempfile.TemporaryDirectory() as tmp, patch.object(config, "PDF_DIR", Path(tmp)), \
             patch.object(fetch.httpx, "AsyncClient", return_value=client):
            first = Paper(paper_id=DOI, title="Test", pdf_url="https://example.test/paper.pdf")
            await fetch.fetch_pdf(first)
            self.assertEqual(Path(first.pdf_path).parent, Path(tmp))
            second = Paper(paper_id=DOI, title="Test", pdf_url=first.pdf_url)
            await fetch.fetch_pdf(second)
            self.assertTrue(second.fetched_from_cache)
            self.assertEqual(first.pdf_path, second.pdf_path)
            self.assertEqual(client.get.await_count, 1)


class ReviewSearch(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        tmp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.stack.enter_context(patch.object(config, "SEARCH_DIR", Path(tmp)))
        self.stack.enter_context(patch.object(config, "SEARCH_TIMEOUT_S", 0.08))
        self.stack.enter_context(patch.object(config, "llm_ready", return_value=False))
        self.stack.enter_context(patch.object(search, "_query_arxiv", AsyncMock(return_value=[])))
        self.stack.enter_context(patch.object(search, "_crossref_fallback", AsyncMock(return_value=([], None))))
        for name in ("openalex_search", "europepmc_search"):
            self.stack.enter_context(patch.object(sources, name, AsyncMock(return_value=([], None))))
        self.paper = Paper(paper_id=DOI, title="HotpotQA study", year=date.today().year)

    async def test_all_providers_start_before_any_finishes(self):
        started = set()
        ready = asyncio.Event()

        def provider(name, result):
            async def call(*args, **kwargs):
                started.add(name)
                if len(started) == 4:
                    ready.set()
                await ready.wait()
                return result
            return call

        with patch.object(config, "llm_ready", return_value=True), \
             patch.object(search, "_query_arxiv", provider("arxiv", [self.paper])), \
             patch.object(sources, "openalex_search", provider("oa", ([], None))), \
             patch.object(sources, "europepmc_search", provider("pmc", ([], None))), \
             patch.object(search, "_web_discovered", provider("web", ([], "web done"))):
            papers, source = await asyncio.wait_for(search.search_papers(["HotpotQA"]), 1)
        self.assertTrue(ready.is_set())
        self.assertEqual(papers[0].paper_id, DOI)
        self.assertNotIn("已跳过", source)

    async def test_slow_primary_and_web_do_not_discard_fast_multisource_results(self):
        stopped = set()

        def slow(name):
            async def call(*args, **kwargs):
                try:
                    await asyncio.sleep(10)
                finally:
                    stopped.add(name)
            return call

        with patch.object(config, "llm_ready", return_value=True), \
             patch.object(search, "_query_arxiv", slow("arxiv")), \
             patch.object(search, "_web_discovered", slow("web")), \
             patch.object(sources, "openalex_search", AsyncMock(return_value=([self.paper.model_dump()], None))):
            papers, source = await asyncio.wait_for(search.search_papers(["HotpotQA"]), 1)
        self.assertEqual(papers[0].paper_id, DOI)
        self.assertEqual(stopped, {"arxiv", "web"})
        self.assertIn("已跳过", source)

    async def test_all_sources_timing_out_raise_tool_error(self):
        async def slow(*args, **kwargs):
            await asyncio.sleep(10)

        with patch.object(search, "_query_arxiv", slow), \
             patch.object(sources, "openalex_search", slow), \
             patch.object(sources, "europepmc_search", slow):
            with self.assertRaises(ToolError) as ctx:
                await asyncio.wait_for(search.search_papers(["HotpotQA"]), 1)
        self.assertIn("已跳过", ctx.exception.reason)

    async def test_transient_multisource_failure_recovers_on_retry(self):
        provider = AsyncMock(side_effect=[([], httpx.ConnectError("connection reset")),
                                          ([self.paper.model_dump()], None)])
        with patch.object(sources, "openalex_search", provider):
            papers, _ = await search.search_papers(["HotpotQA"])
        self.assertEqual(provider.await_count, 2)
        self.assertEqual(papers[0].paper_id, DOI)

    async def test_fallback_recovers_all_primary_connection_failures(self):
        broken = AsyncMock(return_value=([], httpx.ConnectError("connection reset")))
        fallback = AsyncMock(return_value=([self.paper.model_dump()], None))
        with patch.object(search, "_query_arxiv", AsyncMock(side_effect=httpx.ConnectError("reset"))), \
             patch.object(sources, "openalex_search", broken), \
             patch.object(sources, "europepmc_search", broken), \
             patch.object(search, "_crossref_fallback", fallback):
            papers, source = await search.search_papers(["HotpotQA"])
        self.assertEqual(papers[0].paper_id, DOI)
        self.assertIn("Crossref", source)
        fallback.assert_awaited_once()

    async def test_permission_denied_and_rate_limit_are_not_immediately_retried(self):
        for status in (403, 429):
            with self.subTest(status=status):
                provider = AsyncMock(return_value=([], RuntimeError(f"HTTP {status}")))
                await search._resilient_source(provider)
                provider.assert_awaited_once()

    async def test_cancel_stops_all_provider_tasks(self):
        started = set()
        stopped = set()
        ready = asyncio.Event()

        def slow(name):
            async def call(*args, **kwargs):
                started.add(name)
                if len(started) == 3:
                    ready.set()
                try:
                    await asyncio.sleep(10)
                finally:
                    stopped.add(name)
            return call

        with patch.object(search, "_query_arxiv", slow("arxiv")), \
             patch.object(sources, "openalex_search", slow("oa")), \
             patch.object(sources, "europepmc_search", slow("pmc")):
            task = asyncio.create_task(search.search_papers(["HotpotQA"]))
            await asyncio.wait_for(ready.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(started, stopped)


if __name__ == "__main__":
    unittest.main()
