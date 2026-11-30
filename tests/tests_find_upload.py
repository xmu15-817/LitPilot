"""上传找论文：期刊页眉、原论文精确匹配与联网失败降级。"""
import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

import app
import config
import uploads
from tools.base import ToolError

TITLE = "Comparative Genetic Analysis among Saiga tatarica Populations"
DOI = "10.1134/S1062359025614569"
TEXT = f"""71  Page 1 of 13
ISSN 1062-3590, Biology Bulletin, 2026, Vol. 53:71. © Pleiades Publishing, Inc., 2026.
{TITLE}
A. Author, B. Author
Abstract—We investigate genetic differentiation among Saiga populations.
Keywords: COI, Saiga
DOI: {DOI}
INTRODUCTION
Genetic differentiation was measured with mitochondrial DNA.
References
DOI: 10.1234/reference-only
"""


def info(doi=DOI):
    return {"is_paper": True, "arxiv_id": "", "paper": {
        "paper_id": "up-1234567890", "title": TITLE, "year": None,
        "authors": ["A. Author"], "venue": "用户上传", "abstract": "Genetic differentiation",
        "url": "", "pdf_url": "", "pdf_path": "local.pdf", "doi": doi, "origin": "用户上传",
    }}


def result(items=None):
    return {"intent": "find", "query": TITLE, "items": items or [], "notes": [], "rerank": "bm25"}


class UploadedMetadata(unittest.TestCase):
    def test_journal_header_is_not_the_title(self):
        title, _ = uploads._guess_meta(TEXT)
        self.assertEqual(title, TITLE)

    def test_own_doi_and_abstract_are_extracted(self):
        self.assertEqual(uploads._paper_identifiers(TEXT), (DOI, ""))
        abstract = uploads._paper_abstract(TEXT)
        self.assertTrue(abstract.startswith("We investigate"))
        self.assertNotIn("ISSN", abstract)
        self.assertNotIn("Keywords", abstract)

    def test_references_doi_is_not_an_own_identifier(self):
        self.assertEqual(uploads._paper_identifiers("Title\nAbstract\nText\nReferences\nDOI: 10.1234/ref"), ("", ""))

    def test_arxiv_header_id_is_recognised(self):
        self.assertEqual(uploads._paper_identifiers("arXiv:2005.11401v4\nTitle"), ("", "2005.11401"))


class OcrUploadMetadata(unittest.IsolatedAsyncioTestCase):
    async def test_ocr_upload_keeps_identifiers_and_model_metadata(self):
        meta = {"is_paper": True, "title": TITLE, "authors": ["A. Author"],
                "year": 2026, "topic": "Saiga population genetics", "reason": "paper"}
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(config, "PDF_DIR", Path(tmp) / "pdf"), \
             patch.object(uploads, "UPLOAD_DIR", Path(tmp) / "uploads"), \
             patch.object(uploads, "_extract_text", return_value=(TEXT, "ocr")), \
             patch.object(uploads, "_describe", AsyncMock(return_value=meta)):
            saved = await uploads.save_paper(b"%PDF test", "scan.pdf", mock=True)
        self.assertEqual(saved["extracted_by"], "ocr")
        self.assertEqual(saved["paper"]["doi"], DOI)
        self.assertEqual(saved["paper"]["title"], TITLE)
        self.assertEqual(saved["paper"]["year"], 2026)
        self.assertEqual(saved["topic"], "Saiga population genetics")


class UploadFindApi(unittest.TestCase):
    def test_doi_match_is_first_and_uploaded_pdf_is_preserved(self):
        record = {**info()["paper"], "paper_id": DOI, "year": 2026,
                  "source": "Crossref", "sources": ["Crossref"], "why": "exact", "score": 1.0}
        related = {**record, "paper_id": "another", "title": "Saiga population conservation", "doi": "10.1234/other"}
        search = AsyncMock(return_value=result([record, related]))
        exact = AsyncMock(return_value=[record])
        with TestClient(app.app) as client, patch.object(uploads, "save_paper", return_value=info()), \
             patch.object(app.finder, "find", search), patch.object(app.finder, "_crossref_by_doi", exact):
            response = client.post("/api/find/similar?mock=false", content=b"%PDF")
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertTrue(data["matched"])
        self.assertEqual(len(data["items"]), 2)
        first = data["items"][0]
        self.assertEqual(first["title"], TITLE)
        self.assertEqual(first["pdf_path"], "local.pdf")
        self.assertIn("用户上传", first["sources"])
        self.assertIn("Crossref", first["sources"])
        exact.assert_awaited_once_with(DOI)
        self.assertEqual(search.await_args.args[0], TITLE)

    def test_network_failure_still_returns_upload_without_claiming_online_match(self):
        with TestClient(app.app) as client, patch.object(uploads, "save_paper", return_value=info()), \
             patch.object(app.finder, "find", AsyncMock(side_effect=ToolError("find", "offline"))), \
             patch.object(app.finder, "_crossref_by_doi", AsyncMock(return_value=[])):
            response = client.post("/api/find/similar?mock=false", content=b"%PDF")
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertFalse(data["matched"])
        self.assertEqual(data["items"][0]["paper_id"], "up-1234567890")
        self.assertIn("尚未匹配", data["items"][0]["why"])
        self.assertTrue(any("offline" in n for n in data["notes"]))

    def test_exact_title_result_can_match_without_doi(self):
        record = {**info(doi="")["paper"], "paper_id": "online-id", "source": "OpenAlex", "sources": ["OpenAlex"]}
        with TestClient(app.app) as client, patch.object(uploads, "save_paper", return_value=info(doi="")), \
             patch.object(app.finder, "find", AsyncMock(return_value=result([record]))):
            response = client.post("/api/find/similar?mock=false", content=b"%PDF")
        self.assertTrue(response.json()["matched"])
        self.assertEqual(len(response.json()["items"]), 1)

    def test_offline_corpus_does_not_count_as_online_match(self):
        record = {**info()["paper"], "source": "mock", "sources": ["mock"]}
        with TestClient(app.app) as client, patch.object(uploads, "save_paper", return_value=info()), \
             patch.object(app.finder, "find", AsyncMock(return_value=result([record]))), \
             patch.object(app.finder, "_crossref_by_doi", AsyncMock()) as exact:
            response = client.post("/api/find/similar?mock=true", content=b"%PDF")
        self.assertFalse(response.json()["matched"])
        exact.assert_not_awaited()

    def test_selected_upload_reuses_server_pdf_without_network_lookup(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(config, "PDF_DIR", Path(tmp)), \
             patch.object(app.sources, "oa_pdf_for_doi", AsyncMock(side_effect=AssertionError("应使用本地 PDF"))):
            path = Path(tmp) / "up-1234567890.pdf"
            path.write_bytes(b"%PDF")
            seed = app.SeedPaper(**info()["paper"])
            paper = asyncio.run(app._seed_to_paper(seed, 0))
            self.assertEqual(paper.pdf_path, str(path))


if __name__ == "__main__":
    unittest.main()
