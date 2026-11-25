"""venue 归一与 arXiv 发表信息的测试。

这几条都对应真实踩过的情况：`Advances in Neural Information Processing Systems 34`
和 `NeurIPS` 必须收敛成同一个简称；`CoRR` 这种 arXiv 自报的 venue 不能被认成某个会议；
`Accepted at ICML 2024` 这种存在 comment 里的信息要能被认出来。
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

import venues  # noqa: E402
from tools.search_papers import _parse_atom  # noqa: E402


ATOM_SAMPLE = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
  <entry>
    <id>http://arxiv.org/abs/2305.12345v2</id>
    <published>2023-05-19T00:00:00Z</published>
    <title>  A   Test  Paper  </title>
    <summary>abstract text</summary>
    <author><name>Alice</name></author>
    <author><name>Bob</name></author>
    <link title="pdf" href="http://arxiv.org/pdf/2305.12345v2" type="application/pdf"/>
    <arxiv:comment>Accepted at ICML 2024 (oral)</arxiv:comment>
    <arxiv:journal_ref>NeurIPS 2023</arxiv:journal_ref>
  </entry>
</feed>
"""


class VenueDetectTest(unittest.TestCase):
    def test_full_conference_name_normalised(self):
        self.assertEqual(venues.detect("Advances in Neural Information Processing Systems 34"),
                         ("NeurIPS", "CCF-A"))

    def test_abbreviation_and_case(self):
        self.assertEqual(venues.detect("neurips"), ("NeurIPS", "CCF-A"))
        self.assertEqual(venues.detect("Proc. of ACL"), ("ACL", "CCF-A"))

    def test_arxiv_venue_is_not_a_conference(self):
        # arXiv 自报 venue 是 "CoRR" / "arXiv"；认成会议就等于编造发表信息
        self.assertIsNone(venues.detect("CoRR"))
        self.assertIsNone(venues.detect("arXiv"))

    def test_unknown_venue_returns_none(self):
        self.assertIsNone(venues.detect("Journal of Imaginary Studies"))
        self.assertIsNone(venues.detect(""))

    def test_comment_is_used_when_venue_is_arxiv(self):
        item = {"venue": "arXiv", "comment": "Accepted at ICML 2024 (oral)", "year": 2024}
        self.assertEqual(venues.annotate(item)["venue_short"], "ICML")
        self.assertIn("CCF-A", venues.label(item))

    def test_year_falls_back_to_venue_string(self):
        self.assertEqual(venues.year_of("NeurIPS 2021"), "2021")
        self.assertEqual(venues.year_of("no year here"), "")


class ArxivMetaTest(unittest.TestCase):
    def test_journal_ref_and_comment_are_parsed(self):
        papers = _parse_atom(ATOM_SAMPLE)
        self.assertEqual(len(papers), 1)
        p = papers[0]
        self.assertEqual(p.venue, "NeurIPS 2023")      # journal_ref 优先
        self.assertEqual(p.comment, "Accepted at ICML 2024 (oral)")
        self.assertEqual(p.title, "A Test Paper")

    def test_missing_meta_falls_back_to_arxiv(self):
        xml = ATOM_SAMPLE.replace('    <arxiv:comment>Accepted at ICML 2024 (oral)</arxiv:comment>\n', "")
        xml = xml.replace('    <arxiv:journal_ref>NeurIPS 2023</arxiv:journal_ref>\n', "")
        p = _parse_atom(xml)[0]
        self.assertEqual(p.venue, "arXiv")
        self.assertEqual(p.comment, "")


if __name__ == "__main__":
    unittest.main()
