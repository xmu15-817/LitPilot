"""找论文模式的契约测试：意图判断、编号识别、去重合并、种子论文还原。

这些用例不联网。它们锁的是"看起来能用、其实会骗人"的地方：
把综述主题误判成找论文、把同名的会议版和预印本算成两篇、
把用户勾选的论文又去重搜一遍导致表格与勾选对不上。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.append(str(ROOT / ".packages"))

import finder  # noqa: E402


class Intent(unittest.TestCase):
    def test_explicit_find_words(self):
        self.assertEqual(finder.classify("帮我找几篇 RAG 的论文"), "find")
        self.assertEqual(finder.classify("find papers about retrieval"), "find")

    def test_review_topic_stays_review(self):
        self.assertEqual(finder.classify("检索增强生成的切分策略对比"), "review")
        self.assertEqual(finder.classify("面向长文档的检索增强生成综述"), "review")

    def test_bare_ids_are_find(self):
        self.assertEqual(finder.classify("2005.11401"), "find")
        self.assertEqual(finder.classify("10.18653/v1/D18-1429"), "find")

    def test_long_chinese_title_is_find(self):
        self.assertEqual(
            finder.classify("面向私有云运营场景的检索增强生成系统设计与实践"), "find",
        )

    def test_title_case_is_find(self):
        self.assertEqual(
            finder.classify("Retrieval-Augmented Generation for Knowledge-Intensive NLP Tasks"),
            "find",
        )

    def test_verify_words_win(self):
        self.assertEqual(finder.classify("核对一下这篇论文里的数字"), "verify")

    def test_empty_is_review(self):
        self.assertEqual(finder.classify("   "), "review")


class Ids(unittest.TestCase):
    def test_arxiv_id_forms(self):
        self.assertEqual(finder.arxiv_id_of("arXiv:2005.11401v2"), "2005.11401")
        self.assertEqual(finder.arxiv_id_of("https://arxiv.org/abs/2005.11401"), "2005.11401")
        self.assertIsNone(finder.arxiv_id_of("no id here"))

    def test_doi_strips_trailing_punct(self):
        self.assertEqual(
            finder.doi_of("见 https://doi.org/10.18653/v1/D18-1429."),
            "10.18653/v1/D18-1429",
        )


class Dedupe(unittest.TestCase):
    def test_merges_doi_and_pdf_into_arxiv_record(self):
        a = {"paper_id": "2005.11401", "title": "Retrieval-Augmented Generation for NLP",
             "doi": "", "pdf_url": "https://arxiv.org/pdf/2005.11401", "abstract": ""}
        b = {"paper_id": "10.1/x", "title": "Retrieval Augmented Generation for NLP.",
             "doi": "10.1/x", "pdf_url": "", "abstract": "abs"}
        kept, merged = finder._dedupe_counted([a, b])
        self.assertEqual(len(kept), 1)
        self.assertEqual(merged, 1)  # 合并条数要能被界面说出来，而不是悄悄发生
        self.assertEqual(kept[0]["doi"], "10.1/x")
        self.assertEqual(kept[0]["abstract"], "abs")

    def test_keeps_genuinely_different_papers(self):
        a = {"paper_id": "1", "title": "Chunking for Retrieval", "doi": "", "pdf_url": "", "abstract": ""}
        b = {"paper_id": "2", "title": "Reranking for Retrieval", "doi": "", "pdf_url": "", "abstract": ""}
        self.assertEqual(len(finder._dedupe([a, b])), 2)


class Grouping(unittest.TestCase):
    """聚类只做阅读导航，分组错了是误导，所以宁可少分一组。"""

    def test_similar_titles_share_a_group(self):
        items = [
            {"title": "Chunking strategies for retrieval augmented generation"},
            {"title": "Chunking and reranking for retrieval augmented generation"},
            {"title": "Diffusion models for video generation"},
        ]
        groups = finder._cluster(items)
        self.assertEqual(len(groups), 2)

    def test_all_different_titles_stay_separate(self):
        items = [{"title": "Alpha"}, {"title": "Beta"}, {"title": "Gamma"}]
        self.assertEqual(len(finder._cluster(items)), 3)


class Language(unittest.TestCase):
    def test_detects_scripts(self):
        self.assertEqual(finder._language_of("retrieval augmented generation"), "en")
        self.assertEqual(finder._language_of("检索增强生成"), "zh")
        # 日语靠假名识别：全是汉字的日文题名与中文无法区分，这是刻意接受的局限。
        self.assertEqual(finder._language_of("検索拡張生成とは何か"), "ja")
        self.assertEqual(finder._language_of("поиск с расширением"), "ru")
        self.assertEqual(finder._language_of(""), "en")


class Seeds(unittest.TestCase):
    def test_seed_paper_derives_pdf_url_from_arxiv_id(self):
        import asyncio

        import app

        seed = app.SeedPaper(paper_id="2005.11401", title="RAG", year=2020)
        paper = asyncio.run(app._seed_to_paper(seed, 0))
        self.assertEqual(paper.paper_id, "2005.11401")
        self.assertTrue(paper.pdf_url.endswith("2005.11401.pdf"))

    def test_seed_without_id_uses_url_then_placeholder(self):
        import asyncio

        import app

        s1 = app.SeedPaper(title="T", url="https://arxiv.org/abs/2101.00001")
        self.assertEqual(asyncio.run(app._seed_to_paper(s1, 0)).paper_id, "2101.00001")
        s2 = app.SeedPaper(title="Unknown venue paper", url="https://example.org/x")
        paper = asyncio.run(app._seed_to_paper(s2, 3))
        self.assertEqual(paper.paper_id, "seed-4")  # 占位符不会命中缓存，等于强制重下
        self.assertEqual(paper.pdf_url, "")


class Routes(unittest.TestCase):
    def test_find_and_intent_are_registered(self):
        import app

        paths = {getattr(r, "path", "") for r in app.app.routes}
        self.assertIn("/api/find", paths)
        self.assertIn("/api/intent", paths)


if __name__ == "__main__":
    unittest.main()
