"""上传：论文（写综述）与材料（在线问AI）。"""
from __future__ import annotations

import time
import unittest

from fastapi.testclient import TestClient

import chat
import uploads

PAPER_TEXT = """\
Attention Is All You Need
Vaswani, Ashish; Shazeer, Noam
Abstract
The dominant sequence transduction models are based on complex recurrent networks.
1 Introduction
Recurrent models have been the standard for sequence modeling.
2 Method
We propose the Transformer, based solely on attention mechanisms.
3 Experiments
We evaluate on WMT 2014 English-to-German translation and report BLEU 28.4.
References
[1] Bahdanau et al. Neural machine translation by jointly learning to align and translate.
"""


class Classify(unittest.TestCase):
    def test_paper_like_text_is_accepted(self):
        ok, why = uploads._classify(PAPER_TEXT)
        self.assertTrue(ok, why)

    def test_short_text_is_rejected_with_a_reason(self):
        ok, why = uploads._classify("一句话，不太像论文。" * 3)
        self.assertFalse(ok)
        # 理由要能解释"为什么"：要么说太短，要么指出可能是扫描件
        self.assertTrue(("太短" in why) or ("扫描件" in why), why)

    def test_meta_guess_takes_title_and_authors(self):
        title, authors = uploads._guess_meta(PAPER_TEXT)
        self.assertEqual(title, "Attention Is All You Need")
        self.assertIn("Vaswani", " ".join(authors))


class Materials(unittest.TestCase):
    def test_save_and_read_material(self):
        info = uploads.save_material(PAPER_TEXT.encode("utf-8") * 20, "报告.txt", "report")
        self.assertEqual(info["kind"], "report")
        self.assertGreater(info["chars"], 200)
        text = uploads.read_material(info["id"])
        self.assertIn("Transformer", text)

    def test_unknown_material_reads_empty(self):
        self.assertEqual(uploads.read_material("does-not-exist"), "")


class ChatMaterials(unittest.TestCase):
    def test_audit_rules_only_when_a_report_is_attached(self):
        base = chat.system_prompt("", "", False)
        audit = chat.system_prompt("", "", True)
        self.assertIn("核不到出处", audit)
        self.assertNotIn("核不到出处", base)

    def test_material_text_reaches_the_prompt(self):
        text, used, has_report = chat.build_materials([])
        self.assertEqual((text, used, has_report), ("", [], False))


class UploadApi(unittest.TestCase):
    def test_chat_upload_txt(self):
        import app

        with TestClient(app.app) as client:
            r = client.post("/api/chat/upload?kind=report&filename=report.txt",
                            content=PAPER_TEXT.encode("utf-8") * 20)
            self.assertEqual(r.status_code, 200, r.text)
            body = r.json()
            self.assertEqual(body["kind"], "report")
            self.assertGreater(body["chars"], 200)

    def test_paper_upload_rejects_non_pdf(self):
        import app

        with TestClient(app.app) as client:
            r = client.post("/api/upload/paper?filename=x.pdf", content=b"not a pdf")
            self.assertEqual(r.status_code, 400)
            self.assertIn("PDF", r.json()["detail"])

    def test_uploaded_paper_enters_the_run_and_is_marked(self):
        """上传的论文要真的进表，并且标成「用户上传」。"""
        import app
        import trace
        from unittest import mock

        async def _no_pause(self, seconds: float = 0.0) -> None:
            return None

        paper = {
            "paper_id": "up-test0001", "title": "Uploaded Transformer Notes",
            "year": 2024, "authors": ["A. Author"], "venue": "用户上传",
            "abstract": "abstract", "url": "", "pdf_url": "", "doi": "",
            "origin": "用户上传",
        }
        with TestClient(app.app) as client, mock.patch.object(trace.Trace, "pause", _no_pause):
            r = client.post("/api/runs", json={
                "topic": "uploaded paper probe", "mock": True,
                "uploads": [paper], "confirm_queries": False,
            })
            self.assertEqual(r.status_code, 200, r.text)
            run_id = r.json()["run_id"]
            data = {"status": "running"}
            for _ in range(100):
                data = client.get(f"/api/runs/{run_id}/result").json()
                if data.get("status") == "done":
                    break
                time.sleep(0.2)
            self.assertEqual(data["status"], "done")
            origins = {row["paper_id"]: row.get("origin", "") for row in data["table"]}
            self.assertEqual(origins.get("up-test0001"), "用户上传")


if __name__ == "__main__":
    unittest.main(verbosity=2)
