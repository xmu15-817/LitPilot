"""多源合并与重排的单元测试：不联网、不调模型。

这里测的都是"看起来对、其实会骗人"的地方：OpenAlex 的摘要是倒排索引、
去重时字段该并谁、BM25 会不会把无关论文排前面、重排在离线时是否老实退回本地排序。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / ".packages") not in sys.path:
    sys.path.append(str(ROOT / ".packages"))

import rerank  # noqa: E402
import sources  # noqa: E402


class OpenAlexMapping(unittest.TestCase):
    def test_abstract_from_inverted_index(self):
        index = {"Retrieval": [0], "augmented": [1], "generation": [2], "works": [5]}
        text = sources._abstract_from_inverted(index)
        self.assertTrue(text.startswith("Retrieval augmented generation"))
        self.assertIn("…", text)  # 位置断了要标出来，不能假装连续

    def test_openalex_item_fields(self):
        work = {
            "id": "https://openalex.org/W123",
            "doi": "https://doi.org/10.1234/abc",
            "title": "A Paper",
            "publication_year": 2024,
            "authorships": [{"author": {"display_name": "A. Author"}}],
            "primary_location": {"source": {"display_name": "NeurIPS"}},
            "abstract_inverted_index": {"hello": [0], "world": [1]},
            "cited_by_count": 42,
            "best_oa_location": {"pdf_url": "https://example.org/a.pdf"},
        }
        item = sources._openalex_item(work)
        self.assertEqual(item["paper_id"], "10.1234/abc")
        self.assertEqual(item["doi"], "10.1234/abc")
        self.assertEqual(item["pdf_url"], "https://example.org/a.pdf")
        self.assertEqual(item["cited_by"], 42)
        self.assertEqual(item["openalex_id"], "W123")
        self.assertEqual(item["sources"], ["OpenAlex"])
        self.assertEqual(item["authors"], ["A. Author"])

    def test_s2_item_fields(self):
        paper = {
            "paperId": "abc123",
            "title": "S2 Paper",
            "year": 2023,
            "venue": "ACL",
            "authors": [{"name": "B. Author"}],
            "abstract": "abs",
            "externalIds": {"DOI": "10.1/x", "ArXiv": "2101.00001"},
            "citationCount": 7,
            "openAccessPdf": {"url": "https://example.org/s2.pdf"},
            "url": "https://semanticscholar.org/p/abc123",
        }
        item = sources._s2_item(paper)
        self.assertEqual(item["doi"], "10.1/x")
        self.assertEqual(item["arxiv_id"], "2101.00001")
        self.assertEqual(item["cited_by"], 7)
        self.assertEqual(item["pdf_url"], "https://example.org/s2.pdf")


class MergeRules(unittest.TestCase):
    def test_merge_fills_gaps_and_accumulates_sources(self):
        dst = {"title": "T", "doi": "", "pdf_url": "", "sources": ["arXiv"], "cited_by": 3}
        src = {"title": "T", "doi": "10.9/z", "pdf_url": "https://x/y.pdf",
               "sources": ["OpenAlex"], "cited_by": 12, "openalex_id": "W9"}
        sources.merge_extra(dst, src)
        self.assertEqual(dst["doi"], "10.9/z")
        self.assertEqual(dst["pdf_url"], "https://x/y.pdf")
        self.assertEqual(dst["sources"], ["arXiv", "OpenAlex"])
        self.assertEqual(dst["cited_by"], 12)
        self.assertEqual(dst["openalex_id"], "W9")

    def test_merge_does_not_overwrite_existing(self):
        dst = {"title": "T", "doi": "10.keep/me", "pdf_url": "", "sources": ["arXiv"]}
        src = {"doi": "10.drop/me", "sources": ["Crossref"]}
        sources.merge_extra(dst, src)
        self.assertEqual(dst["doi"], "10.keep/me")


class Bm25(unittest.TestCase):
    def test_relevant_first(self):
        items = [
            {"title": "ImageNet Classification with Deep CNNs", "abstract": "cnn"},
            {"title": "Retrieval-Augmented Generation for NLP", "abstract": "rag"},
        ]
        order = rerank.bm25_order("retrieval augmented generation", items)
        self.assertEqual(order[0][0], 1)
        self.assertGreater(order[0][1], order[1][1])

    def test_empty_query_keeps_order(self):
        items = [{"title": "A"}, {"title": "B"}]
        self.assertEqual([i for i, _ in rerank.bm25_order("", items)], [0, 1])

    def test_mock_returns_bm25_method(self):
        import asyncio

        items = [{"title": "RAG survey", "abstract": "x"}, {"title": "CNN", "abstract": "y"}]
        out, method, note = asyncio.run(rerank.rerank("rag", items, mock=True))
        self.assertEqual(method, "bm25")
        self.assertIn("离线", note)
        self.assertEqual(out[0]["title"], "RAG survey")


class Routes(unittest.TestCase):
    def test_cite_route_registered(self):
        sys.path.insert(0, str(ROOT))
        import app

        paths = {getattr(r, "path", "") for r in app.app.routes}
        self.assertIn("/api/cite", paths)
        self.assertIn("/api/find", paths)


class DoajMapping(unittest.TestCase):
    """DOAJ 是中文 OA 期刊唯一的合法入口，字段映射错了整条中文链路就是假的。"""

    def _hit(self, **over):
        bib = {
            "title": "面向私有云运营场景的检索增强生成系统设计与实践",
            "journal": {"title": "电信科学"},
            "year": "2026",
            "author": [{"name": "张三"}, {"name": "李四"}],
            "identifier": [{"type": "doi", "id": "10.11959/j.issn.1000-0801.2026001"}],
            "link": [{"url": "https://example.org/a", "type": "fulltext"}],
            "abstract": "<p>摘要：检索增强生成。</p>",
        }
        bib.update(over)
        return {"bibjson": bib}

    def test_bibjson_to_item(self):
        item = sources._doaj_item(self._hit())
        self.assertEqual(item["title"], "面向私有云运营场景的检索增强生成系统设计与实践")
        self.assertEqual(item["venue"], "电信科学")
        self.assertEqual(item["year"], 2026)
        self.assertEqual(item["doi"], "10.11959/j.issn.1000-0801.2026001")
        self.assertEqual(item["source"], "DOAJ")
        self.assertEqual(item["sources"], ["DOAJ"])
        self.assertEqual(item["authors"], ["张三", "李四"])
        self.assertEqual(item["venue_lang"], "zh")
        self.assertEqual(item["abstract"], "摘要：检索增强生成。")  # HTML 标签要去掉

    def test_pdf_link_picked_only_when_it_is_a_pdf(self):
        item = sources._doaj_item(self._hit(link=[
            {"url": "https://example.org/landing", "type": "fulltext"},
            {"url": "https://example.org/paper.PDF", "type": "fulltext"},
        ]))
        self.assertEqual(item["pdf_url"], "https://example.org/paper.PDF")
        self.assertEqual(item["url"], "https://example.org/landing")

    def test_english_item_has_no_zh_lang(self):
        item = sources._doaj_item(self._hit(title="Open Access Retrieval", journal={"title": "J. Tests"}))
        self.assertEqual(item["venue_lang"], "")

    def test_missing_title_is_dropped(self):
        self.assertIsNone(sources._doaj_item(self._hit(title="")))

    def test_has_cjk(self):
        self.assertTrue(sources.has_cjk("检索增强"))
        self.assertFalse(sources.has_cjk("retrieval augmented"))


class ChineseVenues(unittest.TestCase):
    def test_chinese_journal_detected(self):
        import venues

        self.assertEqual(venues.detect("计算机研究与发展"), ("计算机研究与发展", "CCF-A"))
        self.assertEqual(venues.detect("软件学报"), ("软件学报", "CCF-A"))

    def test_annotate_sets_zh_lang(self):
        import venues

        item = venues.annotate({"title": "x", "venue": "中文信息学报", "year": 2023})
        self.assertEqual(item["venue_short"], "中文信息学报")
        self.assertEqual(item["venue_lang"], "zh")

    def test_english_venue_not_marked_zh(self):
        import venues

        item = venues.annotate({"title": "x", "venue": "NeurIPS 2021"})
        self.assertEqual(item["venue_short"], "NeurIPS")
        self.assertNotEqual(item.get("venue_lang"), "zh")

    def test_tokenize_handles_chinese(self):
        toks = rerank.tokenize("检索增强 RAG")
        self.assertIn("rag", toks)
        self.assertTrue(any("检索" in t or t == "检索" for t in toks))


class Github(unittest.TestCase):
    """GitHub 只是"可能相关的代码"线索：搜索词构造与字段映射必须诚实。"""

    def test_query_drops_stopwords_and_caps_six(self):
        q = sources._github_query("Towards a Better Metric for Evaluating Question Generation Systems")
        self.assertNotIn("for", q.split())
        self.assertLessEqual(len(q.split()), 6)
        self.assertIn("Metric", q)

    def test_query_is_empty_for_chinese_title(self):
        self.assertEqual(sources._github_query("面向私有云的检索增强生成系统"), "")

    def test_keyword_hit_counts_query_coverage(self):
        self.assertAlmostEqual(sources._keyword_hit("rag chunking", "rag-chunking toolkit"), 1.0)
        self.assertEqual(sources._keyword_hit("rag chunking", "image classifier"), 0.0)

    def test_item_mapping(self):
        item = sources._github_item({
            "full_name": "owner/repo", "html_url": "https://github.com/owner/repo",
            "stargazers_count": 321, "description": "retrieval augmented generation toolkit",
            "language": "Python", "pushed_at": "2025-03-04T10:00:00Z",
        })
        self.assertEqual(item["repo"], "owner/repo")
        self.assertEqual(item["stars"], 321)
        self.assertEqual(item["updated"], "2025-03-04")

    def test_code_route_registered(self):
        sys.path.insert(0, str(ROOT))
        import app

        paths = {getattr(r, "path", "") for r in app.app.routes}
        self.assertIn("/api/code", paths)


if __name__ == "__main__":
    unittest.main()
