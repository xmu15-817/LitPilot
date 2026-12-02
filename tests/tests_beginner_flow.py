"""Beginner exploration, selection boundaries, and citation-linked explanations."""
import asyncio
from contextlib import ExitStack
from datetime import date
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import beginner_analysis
import config
import executor
import exploration
import hitl
import planner
import synth
from schema import Claim, Evidence, EvidenceLevel, Paper, RunResult, TableRow
from tools.base import ToolError


def paper(pid, title):
    return Paper(paper_id=pid, title=title, year=date.today().year)


def claim(pid, cid, text="研究了情境描述与责任判断的关系"):
    return Claim(claim_id=cid, paper_id=pid, text=text, evidence=Evidence(evid_id=cid, claim_id=cid,
        paper_id=pid, quote="We evaluated the influence of descriptions on responsibility judgments.",
        level=EvidenceLevel.A, matching_version=2, page=2))


class ExplorationTests(unittest.TestCase):
    def test_philosophy_map_has_distinct_questions_and_legacy_is_empty(self):
        mapping = exploration.topic_map("决定论与道德责任", ["determinism moral responsibility"])
        self.assertEqual(len(mapping["axes"]), 3)
        self.assertIn("理论", mapping["axes"][0]["label"])
        self.assertTrue(all("determinism" in axis["query"] for axis in mapping["axes"]))
        old = RunResult(run_id="old", topic="t", mock=True)
        self.assertEqual(old.topic_map, {})
        self.assertEqual(old.judgement.beginner_summary, {})

    def test_diverse_selection_respects_cap_focus_and_real_representatives(self):
        mapping = exploration.topic_map("t", ["retrieval"])
        mapping["selected_direction"] = mapping["axes"][1]["label"]
        papers = [paper("s", "Retrieval survey review"), paper("s2", "Retrieval review"),
                  paper("m", "Retrieval method experiment"), paper("d", "Retrieval debate evaluation")]
        report = exploration.coverage(mapping, papers, 3)
        selected = exploration.diverse_selection(papers, report, 3)
        self.assertEqual({p.paper_id for p in selected}, {"s", "m", "d"})
        self.assertEqual(selected[0].paper_id, "m")
        self.assertEqual(report["routes"][0]["representatives"][0]["title"], papers[0].title)
        self.assertEqual(len(exploration.merge_candidates(papers, [paper("other", papers[0].title)])), 4)


class AnalysisTests(unittest.TestCase):
    def test_summary_rejects_unknown_refs_unlocated_quotes_and_single_paper_comparison(self):
        claims = [claim("a", "a1"), claim("b", "b1")]
        claims[1].evidence.level = EvidenceLevel.C
        raw = {"overview": [{"text": "forged", "claim_ids": ["unknown"]}],
               "synthesis": [{"text": "unsupported", "claim_ids": ["a1", "b1"]}]}
        result = beginner_analysis.build("t", [], claims, raw)
        self.assertFalse(result["sections"]["synthesis"])
        self.assertNotIn("forged", str(result))

    def test_two_paper_explanation_preserves_interpretation_and_evidence(self):
        raw = {"disagreements": [{"text": "不同的情境设计可能影响参与者的理解，需要继续检查。", "claim_ids": ["a1", "b1"]}],
               "concepts": [{"text": "责任判断指参与者对情境中人物是否应受责备的回答。", "claim_ids": ["a1"]}]}
        result = beginner_analysis.build("责任判断", [], [claim("a", "a1"), claim("b", "b1")], raw)
        entry = result["sections"]["disagreements"][0]
        self.assertEqual(entry["kind"], "interpretation")
        self.assertEqual(entry["paper_ids"], ["a", "b"])
        self.assertTrue(result["sections"]["concepts"])

    def test_empty_evidence_never_generates_themed_claims(self):
        result = beginner_analysis.build("t", [], [], {"overview": [{"text": "free text", "claim_ids": []}]})
        self.assertTrue(all(not values for values in result["sections"].values()))


class FlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        tmp = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        for name in ("RUNS_DIR", "MEMORY_DIR", "SEARCH_DIR"):
            if hasattr(config, name):
                target = tmp / name
                target.mkdir()
                self.stack.enter_context(patch.object(config, name, target))
        self.stack.enter_context(patch.object(config, "llm_ready", return_value=False))
        self.stack.enter_context(patch.object(executor.memory, "remember", return_value=[]))
        self.stack.enter_context(patch.object(executor.memory, "related", return_value=[]))
        self.stack.enter_context(patch.object(executor.memory, "count", return_value=0))
        self.stack.enter_context(patch.object(executor, "_first_pass_paper", AsyncMock()))
        self.trace = type("T", (), {"emit": lambda *a, **kw: None, "pause": AsyncMock(), "close": lambda *a: None, "paused_s": 0})()

    async def test_candidate_pool_is_larger_than_reading_cap_and_supplement_is_once(self):
        initial = [paper("a", "Retrieval survey"), paper("b", "Retrieval review")]
        extra = [paper("c", "Retrieval method"), paper("d", "Retrieval evaluation")]
        search = AsyncMock(side_effect=[(initial, "initial"), (extra, "supplement")])
        with patch.object(executor, "search_papers", search):
            result = await executor.execute("beginner-test", "retrieval", mock=True, inject_fault=False,
                limit=2, trace=self.trace, enable_critic=False)
        self.assertEqual(search.await_count, 2)
        self.assertGreater(search.await_args_list[0].kwargs["limit"], 2)
        self.assertIn("anchor_queries", search.await_args_list[1].kwargs)
        self.assertEqual(len(result.papers), 2)
        self.assertEqual(result.coverage["candidate_count"], 4)
        self.assertEqual(result.coverage["supplement_added"], 2)
        self.assertEqual(result.search_screening["selected"], 2)

    async def test_seeded_papers_skip_exploration_network(self):
        with patch.object(executor, "search_papers", AsyncMock()) as search:
            result = await executor.execute("seed-beginner", "retrieval", mock=True, inject_fault=False,
                seeds=[paper("chosen", "My chosen paper")], limit=1, trace=self.trace, enable_critic=False)
        search.assert_not_called()
        self.assertEqual(result.papers[0].paper_id, "chosen")

    async def test_supplement_failure_preserves_initial_candidates(self):
        with patch.object(executor, "search_papers", AsyncMock(side_effect=[([paper("a", "Retrieval review")], "ok"), ToolError("search", "offline")])):
            result = await executor.execute("supp-failure", "retrieval", mock=True, inject_fault=False,
                limit=1, trace=self.trace, enable_critic=False)
        self.assertEqual(len(result.papers), 1)
        self.assertTrue(result.coverage["supplement_error"])
        self.assertEqual(result.search_screening["status"], "ok")

    async def test_confirm_gate_has_material_backed_map_and_reuses_unchanged_pool(self):
        source = [paper("s", "Retrieval survey method evaluation")]
        with patch.object(executor, "search_papers", AsyncMock(return_value=(source, "ok"))) as search, \
             patch.object(hitl, "wait", AsyncMock(return_value={})):
            result = await executor.execute("map-gate", "retrieval", mock=True, inject_fault=False,
                limit=1, confirm_queries=True, trace=self.trace, enable_critic=False)
        self.assertEqual(result.topic_map["status"], "metadata_grounded")
        self.assertTrue(result.topic_map["axes"][0]["representatives"])
        self.assertLessEqual(search.await_count, 2)
