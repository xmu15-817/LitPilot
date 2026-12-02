"""Regression boundaries for extraction presence, attribution and targeted repair."""
import importlib
import unittest
from unittest.mock import AsyncMock, patch

from schema import CellEvidence, ExtractedField, Metric, Paper, PaperStatus, OriginEvidence, RunResult
from tools.attribution import confirmed_own
from tools.cell_evidence import verify_cells
from tools.quality_stats import quality_stats
from tools.run_origin_eval import evaluate, make_case
from tools.targeted_extraction import passages
from tools.comparisons import compare_metrics
from tools.build_table import build_rows
from evaluation import score

extract = importlib.import_module("tools.extract_claims")


class AttributionReference(unittest.TestCase):
    def test_frozen_labels_and_before_after_false_promotions(self):
        report = evaluate()
        for case in report["cases"]:
            with self.subTest(case=case["id"]):
                self.assertEqual(case["after"], case["expected"])
        self.assertEqual(report["after"]["own_false_positive"], 0)
        self.assertGreater(report["before"]["own_false_negative"], report["after"]["own_false_negative"])
        self.assertIsNone(report["human_correctness"])

    def test_reverification_is_idempotent_and_invalidates_stale_location(self):
        case = {"id": "repeat", "model": "CalibRAG", "quote": "CalibRAG achieves 80.1 EM.",
                "chain": [{"role": "setup", "quote": "We evaluate CalibRAG on Natural Questions."}]}
        field, paper, pages = make_case(case)
        verify_cells(field, paper, pages)
        self.assertTrue(confirmed_own(field.metrics[0]))
        once = field.model_dump()
        verify_cells(field, paper, pages)
        self.assertEqual(once, field.model_dump())
        paper.document_sha256 = "different-document"
        verify_cells(field, paper, [case["quote"]])
        self.assertFalse(confirmed_own(field.metrics[0]))
        self.assertEqual(field.metrics[0].origin_chain[0].evidence.document_sha256, "different-document")

    def test_provenance_cannot_promote_wrong_number_or_negated_quote(self):
        for page in ("CalibRAG achieves 80.2 EM.", "CalibRAG does not achieve 80.1 EM."):
            field, paper, pages = make_case({"id": "wrong", "model": "CalibRAG", "quote": "CalibRAG achieves 80.1 EM.",
                "chain": [{"role": "setup", "quote": "We evaluate CalibRAG."}], "pages": [page, "We evaluate CalibRAG."]})
            verify_cells(field, paper, pages)
            self.assertFalse(confirmed_own(field.metrics[0]))

    def test_client_cannot_supply_confirmed_origin_or_locators(self):
        raw = {"metrics": [{"name": "EM", "value": "80.1", "origin_status": "confirmed", "origin_version": 3,
            "result_origin": "own_experiment", "origin_chain": [{"role": "setup", "evidence":
                {"quote": "fake", "status": "located", "page": 8, "document_sha256": "forged"}}, {"role": []}]}]}
        field, _ = extract._to_models(Paper(paper_id="p", title="Paper"), raw, "full_text")
        self.assertFalse(confirmed_own(field.metrics[0]))
        ev = field.metrics[0].origin_chain[0].evidence
        self.assertEqual(ev.status, "unverified")
        self.assertIsNone(ev.page)


class SeparateStatistics(unittest.TestCase):
    def setUp(self):
        self.field, self.paper, self.pages = make_case({"id": "stats", "quote": "CalibRAG achieves 80.1 EM."})
        self.field.method, self.field.dataset = "CalibRAG", "Natural Questions"
        self.field.field_evidence = {k: CellEvidence(quote=v) for k, v in
                                    {"method": "We introduce CalibRAG.", "dataset": "We use Natural Questions."}.items()}
        self.pages += ["We introduce CalibRAG.", "We use Natural Questions."]
        verify_cells(self.field, self.paper, self.pages)

    def test_pending_is_filled_and_located_but_not_experiment_ready(self):
        q = quality_stats([self.paper], [self.field])
        self.assertEqual((q["field_completeness"], q["field_location_rate"], q["experiment_ready_rate"]), (1, 1, 0))
        self.assertEqual(q["metric_counts"], {"extracted": 1, "located": 1, "aligned": 1, "origin_confirmed": 0, "cited": 0, "pending": 1})
        self.assertTrue(self.field.complete)
        self.assertFalse(self.field.experiment_ready)
        self.assertEqual(self.field.missing_reasons["metrics"].code, "origin_unconfirmed")

    def test_failed_candidates_remain_in_denominator_background_excluded(self):
        failed = Paper(paper_id="failed", title="Missing field")
        background = Paper(paper_id="background", title="Survey", paper_type="survey")
        q = quality_stats([self.paper, failed, background], [self.field])
        self.assertEqual(q["field_completeness"], .5)
        self.assertEqual((q["field_papers_total"], q["background_papers"]), (2, 1))

    def test_empty_and_non_numeric_values_are_not_complete_observations(self):
        for value in ("", "not available", "unreported"):
            self.field.metrics[0].value = value
            self.assertEqual(quality_stats([self.paper], [self.field])["field_completeness"], 0)

    def test_v3_evaluation_does_not_reuse_legacy_complete_or_conflate_ccr(self):
        self.field.complete = False
        run = RunResult(run_id="quality", topic="topic", mock=True, plan=[], papers=[self.paper], fields=[self.field], claims=[], table=[])
        row = score({"id": "q", "topic": "topic"}, run)
        self.assertEqual(row["field_completeness"], 1)
        self.assertEqual(row["cite_rate"], 0)
        self.assertEqual(row["metric_counts"]["pending"], 1)
        self.assertEqual(row["metric_definition_version"], 3)
        self.assertIsNone(row["human_correctness"])

    def test_raw_fill_never_enables_comparison(self):
        rows = build_rows([self.paper, self.paper.model_copy(update={"paper_id": "other"})],
                          {self.paper.paper_id: self.field, "other": self.field}, {})
        self.assertEqual(compare_metrics(rows)[0].status, "needs_review")


class GapSpecificRepair(unittest.IsolatedAsyncioTestCase):
    def prepared(self):
        field, paper, pages = make_case({"id": "repair", "model": "CalibRAG", "quote": "CalibRAG achieves 80.1 EM."})
        field.method, field.dataset = "CalibRAG", "Natural Questions"
        field.field_evidence = {k: CellEvidence(quote=field.metrics[0].evidence.quote) for k in ("method", "dataset")}
        verify_cells(field, paper, pages)
        return field, paper, pages

    def test_origin_gap_does_not_repeat_numeric_extraction(self):
        field, _, _ = self.prepared()
        gaps = extract.supplement_gaps(field)
        self.assertIn("origin", {g["kind"] for g in gaps})
        self.assertNotIn("numeric_quote", {g["kind"] for g in gaps})
        self.assertIn("conditions", {g["kind"] for g in gaps})

    def test_same_seen_setup_can_be_selected_for_origin_not_numeric_scan(self):
        text = "We evaluate CalibRAG on Natural Questions. " * 10
        context, audit = passages([text], [], text, gaps=[{"kind": "origin", "result_model": "CalibRAG"}])
        self.assertTrue(context)
        self.assertEqual(audit[0]["gap_kinds"], ["origin"])
        self.assertEqual(passages([text], [], text, gaps=[{"kind": "numeric_quote"}])[0], "")

    def test_merge_unions_partial_chain_without_duplicating_or_erasing_values(self):
        field, paper, pages = self.prepared()
        added = field.model_copy(deep=True)
        added.metrics[0].origin_chain = [OriginEvidence(role="setup", evidence=CellEvidence(quote="We evaluate CalibRAG."))]
        added.metrics[0].split = "test"
        added.metrics[0].context_evidence["split"] = CellEvidence(quote="We use the test split.")
        verify_cells(added, paper, pages + ["We evaluate CalibRAG.", "We use the test split."])
        extract._merge_supplement(field, added)
        verify_cells(field, paper, pages + ["We evaluate CalibRAG.", "We use the test split."])
        self.assertEqual(len(field.metrics), 1)
        self.assertEqual(field.metrics[0].value, "80.1")
        self.assertTrue(confirmed_own(field.metrics[0]))
        self.assertEqual(field.metrics[0].context_evidence["split"].status, "located")

    def test_different_setting_is_not_merged(self):
        field, _, _ = self.prepared()
        field.metrics[0].split = "test"
        added = field.model_copy(deep=True)
        added.metrics[0].split = "dev"
        extract._merge_supplement(field, added)
        self.assertEqual(len(field.metrics), 2)

    async def test_supplement_prompt_names_actual_gap_and_remains_one_call(self):
        field, paper, pages = self.prepared()
        raw = {"paper_type": "empirical", "method": field.method, "dataset": field.dataset,
               "field_evidence": {k: v.model_dump() for k, v in field.field_evidence.items()},
               "metrics": [field.metrics[0].model_dump()], "claims": []}
        call = AsyncMock(side_effect=[raw, {"metrics": []}])
        with patch.object(extract.llm, "chat_json", call):
            result, _, _ = await extract.extract_claims(paper, [{"name": "Results", "page": 1, "text": pages[0]}],
                        pages=pages + ["We evaluate CalibRAG on Natural Questions. " * 5])
        self.assertEqual(call.await_count, 2)
        prompt = call.await_args_list[1].args[1]
        self.assertIn('"kind": "origin"', prompt)
        self.assertNotIn('"kind": "numeric_quote"', prompt)
        self.assertEqual(result.metrics[0].value, "80.1")
        self.assertEqual(result.supplement_status, "completed")
