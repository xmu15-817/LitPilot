"""Academic safeguards: per-cell evidence, conservative comparisons and scoped ideas."""
import asyncio
import hashlib
import importlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

import app
import config
import chat
import synth
from schema import CellEvidence, EvidenceLevel, ExtractedField, Metric, Paper, PaperStatus, RunResult, TableRow
from tools.build_table import build_rows, compare_paragraph
from tools.cell_evidence import CONDITIONS, verify_cells
from tools.comparisons import compare_metrics, shared_datasets

extract = importlib.import_module("tools.extract_claims")


def paper():
    return Paper(paper_id="p1", title="First study", status=PaperStatus.FETCHED, document_sha256="test-hash")


def observation(value="80.1", **changes):
    data = dict(name="EM", value=value, dataset="SQuAD", split="test", protocol="official evaluation",
                metric_definition="Exact Match", setting="zero-shot", unit="percent", result_origin="own_experiment")
    data.update(changes)
    return Metric(**data, evidence=CellEvidence(quote=f"On SQuAD we report {value} EM."),
                  origin_evidence=CellEvidence(quote=f"On SQuAD we report {value} EM."),
                  context_evidence={name: CellEvidence(quote=f"{name}: {data[name]}.") for name in CONDITIONS})


def located_metric(**changes):
    metric = observation(**changes)
    field = ExtractedField(paper_id="p1", metrics=[metric])
    pages = [metric.evidence.quote, "\n".join(e.quote for e in metric.context_evidence.values())]
    verify_cells(field, paper(), pages)
    return field.metrics[0]


def row(pid, dataset="SQuAD", metric=None):
    return TableRow(paper_id=pid, title=f"Study {pid}", method="Method", dataset=dataset,
                    used_in_conclusion=True, worst_level=EvidenceLevel.A,
                    metrics=[metric] if metric else [])


class CellGrounding(unittest.TestCase):
    def test_cell_has_its_own_page_quote_and_document_identity(self):
        field = ExtractedField(paper_id="p1", method="Method", metrics=[observation()],
                               field_evidence={"method": CellEvidence(quote="Our method uses a retriever.", page=999, status="located")})
        pages = ["Introduction", "Our method uses a retriever.\nOn SQuAD we report 80.1 EM."]
        verify_cells(field, paper(), pages)
        evidence = field.metrics[0].evidence
        self.assertEqual((evidence.status, evidence.page, evidence.document_sha256), ("located", 2, "test-hash"))
        self.assertEqual(field.field_evidence["method"].page, 2)
        self.assertIn("人工复核", evidence.note)

    def test_wrong_number_in_a_real_quote_is_not_verified(self):
        metric = observation(value="90.1")
        metric.evidence.quote = "On SQuAD we report 80.1 EM."
        field = ExtractedField(paper_id="p1", metrics=[metric])
        verify_cells(field, paper(), [metric.evidence.quote])
        self.assertEqual(metric.evidence.status, "mismatch")

    def test_number_must_not_match_inside_a_different_number(self):
        metric = observation(value="80.1")
        metric.evidence.quote = "We report 180.1 EM."
        field = ExtractedField(paper_id="p1", metrics=[metric])
        verify_cells(field, paper(), [metric.evidence.quote])
        self.assertEqual(metric.evidence.status, "mismatch")

    def test_wrong_metric_label_is_not_verified(self):
        metric = observation()
        metric.evidence.quote = "We report 80.1 F1."
        verify_cells(ExtractedField(paper_id="p1", metrics=[metric]), paper(), [metric.evidence.quote])
        self.assertEqual(metric.evidence.status, "mismatch")

    def test_model_cannot_forge_a_page_or_verification_status(self):
        metric = observation()
        metric.evidence.page, metric.evidence.status = 999, "located"
        verify_cells(ExtractedField(paper_id="p1", metrics=[metric]), paper(), ["Other text"])
        self.assertEqual(metric.evidence.status, "unverified")
        self.assertIsNone(metric.evidence.page)

    def test_abstract_only_does_not_become_full_text_cell_evidence(self):
        metric = observation()
        doc = paper()
        doc.status = PaperStatus.SUMMARY_ONLY
        verify_cells(ExtractedField(paper_id="p1", metrics=[metric]), doc, [metric.evidence.quote])
        self.assertEqual(metric.evidence.status, "unverified")

    def test_row_grade_does_not_verify_legacy_metric_cells(self):
        legacy = row("p1", metric=Metric(name="EM", value="80.1"))
        again = TableRow.model_validate_json(legacy.model_dump_json())
        self.assertEqual(again.worst_level, EvidenceLevel.A)
        self.assertEqual(again.metrics[0].evidence.status, "unverified")

    def test_context_condition_requires_its_actual_value_in_its_quote(self):
        metric = observation(split="test")
        metric.context_evidence["split"].quote = "We use the validation split."
        verify_cells(ExtractedField(paper_id="p1", metrics=[metric]), paper(),
                     [metric.evidence.quote, metric.context_evidence["split"].quote])
        self.assertEqual(metric.context_evidence["split"].status, "mismatch")

    def test_percentage_unit_can_be_adjacent_to_a_number(self):
        metric = observation(unit="%")
        metric.context_evidence["unit"].quote = "We report 80.1% EM."
        verify_cells(ExtractedField(paper_id="p1", metrics=[metric]), paper(),
                     [metric.evidence.quote, metric.context_evidence["unit"].quote])
        self.assertEqual(metric.context_evidence["unit"].status, "located")

    def test_alias_not_aligned_is_explicitly_a_review_item_not_a_wrong_number_verdict(self):
        metric = observation()
        metric.evidence.quote = "We report 80.1 exact match."
        verify_cells(ExtractedField(paper_id="p1", metrics=[metric]), paper(), [metric.evidence.quote])
        self.assertEqual(metric.evidence.status, "mismatch")
        self.assertIn("EM", metric.evidence.note)
        self.assertIn("不能据此判定数值错误", metric.evidence.note)

    def test_extraction_preserves_cell_sources_but_discards_claimed_verification(self):
        data = {"method": "Method", "dataset": "SQuAD", "metrics": [{
            "name": "EM", "value": "80.1", "dataset": "SQuAD", "split": "test",
            "evidence": {"quote": "80.1 EM", "page": 999, "status": "located", "table": "Table 2"},
            "context_evidence": {"split": {"quote": "test split"}},
        }], "field_evidence": {"method": {"quote": "Our method"}}}
        field, _ = extract._to_models(paper(), data, "full_text")
        self.assertEqual(field.metrics[0].evidence.quote, "80.1 EM")
        self.assertEqual(field.metrics[0].evidence.table, "Table 2")
        self.assertEqual(field.metrics[0].evidence.status, "unverified")
        self.assertIsNone(field.metrics[0].evidence.page)
        self.assertEqual(field.field_evidence["method"].quote, "Our method")
        self.assertEqual(build_rows([paper()], {"p1": field}, {})[0].field_evidence["method"].quote, "Our method")


class ComparisonRules(unittest.TestCase):
    def test_common_datasets_are_intersection_not_union(self):
        rows = [row("1", "SQuAD, HotpotQA"), row("2", "HotpotQA, TriviaQA")]
        self.assertEqual(shared_datasets(rows), ["HotpotQA"])
        summary = compare_paragraph(rows)
        self.assertIn("全部共同列出的数据集：HotpotQA", summary)
        self.assertNotIn("SQuAD", summary)
        self.assertNotIn("TriviaQA", summary)

    def test_disjoint_unknown_and_single_paper_are_not_shared_datasets(self):
        self.assertEqual(shared_datasets([row("1", "SQuAD"), row("2", "TriviaQA")]), [])
        self.assertEqual(shared_datasets([row("1", "未抽取到"), row("2", "未抽取到")]), [])
        self.assertEqual(shared_datasets([row("1")]), [])

    def test_same_name_without_protocol_metadata_is_not_enough(self):
        rows = [row("1", metric=Metric(name="EM", value="80.1")), row("2", metric=Metric(name="EM", value="85.0"))]
        check = compare_metrics(rows)[0]
        self.assertEqual(check.status, "needs_review")
        self.assertTrue(any("评测协议" in reason for reason in check.reasons))

    def test_different_splits_or_units_prevent_direct_comparison(self):
        for changes, label in [({"split": "validation"}, "数据划分"), ({"unit": "fraction"}, "单位")]:
            with self.subTest(changes=changes):
                check = compare_metrics([row("1", metric=located_metric()), row("2", metric=located_metric(**changes))])[0]
                self.assertEqual(check.status, "not_comparable")
                self.assertTrue(any(label in reason for reason in check.reasons))

    def test_fully_located_equal_conditions_still_require_human_review(self):
        check = compare_metrics([row("1", metric=located_metric()), row("2", metric=located_metric(value="85.0"))])[0]
        self.assertEqual(check.status, "conditions_match")
        self.assertIn("人工确认", check.reasons[0])
        self.assertNotIn("优于", "".join(check.reasons))

    def test_claimed_equal_context_without_quotes_is_incomplete(self):
        check = compare_metrics([row("1", metric=observation()), row("2", metric=observation())])[0]
        self.assertEqual(check.status, "needs_review")

    def test_unknown_conditions_do_not_trigger_old_comparison_claims(self):
        rows = [row("1", metric=observation()), row("2", metric=observation())]
        judgement = synth._rules("QA", rows, [])
        self.assertFalse(any("数字可以横向比" in s or "最直接的比较口径" in s for s in judgement.consensus))
        self.assertTrue(any("不完整" in s for s in judgement.divergence))


class ScopedResearch(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.rows = [row("p1", metric=Metric(name="EM", value="80.1"))]

    def test_missing_extraction_is_not_called_missing_research(self):
        jd = synth._rules("QA", [TableRow(paper_id="p1", title="One study")], [])
        self.assertIn("未同时抽取到", jd.gaps[0])
        self.assertIn("不等于作者未报告", jd.gaps[0])
        self.assertNotIn("5 篇", "".join(jd.gaps))
        self.assertEqual(jd.scope_version, 1)
        self.assertTrue(jd.scope_note)
        self.assertTrue(all(idea.status == "unverified" for idea in jd.research_ideas))

    async def test_model_cannot_override_observations_or_inject_global_gaps(self):
        raw = {"consensus": ["Our method is best"], "gaps": ["整个领域尚无人研究，首次填补空白"],
               "inspiration": ["An ungrounded invention"]}
        expected = synth._rules("QA", self.rows, [])
        with patch.object(config, "llm_ready", return_value=True), patch.object(synth.llm, "chat_json", AsyncMock(return_value=raw)):
            got = await synth.judgement("QA", self.rows, [], mock=False)
        self.assertEqual(got.consensus, expected.consensus)
        self.assertEqual(got.gaps, expected.gaps)
        self.assertNotIn("填补", got.model_dump_json())

    async def test_structured_question_has_paper_basis_and_verification_steps(self):
        raw = {"research_ideas": [{"question": "统一条件后，方法差异是否仍然存在？", "experiment": "统一划分后复现两种方法。",
                "paper_ids": ["p1"], "basis": "Forged basis", "verification_steps": ["检索同义词和引文。", "回原文核对设置。"]}]}
        with patch.object(config, "llm_ready", return_value=True), patch.object(synth.llm, "chat_json", AsyncMock(return_value=raw)):
            got = await synth.judgement("QA", self.rows, [], mock=False)
        self.assertEqual(got.source, "rule+llm_ideas")
        self.assertEqual(got.research_ideas[0].paper_ids, ["p1"])
        self.assertNotIn("Forged", got.research_ideas[0].basis)
        self.assertIn("Study p1", got.research_ideas[0].basis)
        self.assertIn("待验证", got.inspiration[0])

    def test_unknown_papers_absolute_novelty_and_absence_claims_are_rejected(self):
        entry = {"question": "统一条件后是否存在差异？", "experiment": "统一条件后复现方法。", "paper_ids": ["p1"],
                 "verification_steps": ["扩大引文检索。", "核对实验设置。"]}
        for change in [{"paper_ids": ["made-up"]}, {"question": "能否首次填补研究空白？"},
                       {"experiment": "补上作者未报告的消融。"}, {"verification_steps": ["Only one step"]}]:
            with self.subTest(change=change):
                self.assertEqual(synth._ideas({"research_ideas": [{**entry, **change}]}, self.rows), [])

    def test_legacy_report_cannot_claim_new_scope_or_cell_verification(self):
        old = RunResult.model_validate({"run_id": "old", "topic": "t", "mock": True,
                                       "table": [{"paper_id": "p1", "title": "Study", "metrics": [{"name": "EM", "value": "80"}]}]})
        self.assertEqual(old.judgement.scope_version, 0)
        self.assertEqual(old.table[0].metrics[0].evidence.status, "unverified")


class PdfEvidenceAccess(unittest.TestCase):
    def test_chat_does_not_reintroduce_unchecked_historical_gap_claims(self):
        legacy = RunResult(run_id="legacy", topic="test", mock=True)
        legacy.judgement.gaps = ["整个领域尚无人研究"]
        with tempfile.TemporaryDirectory() as tmp, patch.object(config, "RUNS_DIR", Path(tmp)):
            (Path(tmp) / "legacy.json").write_text(legacy.model_dump_json(), encoding="utf-8")
            summary = chat._run_summary("legacy")
        self.assertNotIn("尚无人研究", summary)
        self.assertIn("历史报告未完成范围校验", summary)

    def test_pdf_access_checks_run_index_path_and_document_version(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(config, "RUNS_DIR", Path(tmp) / "runs"), \
             patch.object(config, "PDF_DIR", Path(tmp) / "pdf"), TestClient(app.app) as client:
            config.RUNS_DIR.mkdir()
            config.PDF_DIR.mkdir()
            path = config.PDF_DIR / "paper.pdf"
            original = b"%PDF-1.4 test"
            path.write_bytes(original)
            doc = paper()
            doc.pdf_path, doc.document_sha256 = str(path), hashlib.sha256(original).hexdigest()
            report = RunResult(run_id="proof", topic="test", mock=False, papers=[doc])
            record = config.RUNS_DIR / "proof.json"
            record.write_text(report.model_dump_json(), encoding="utf-8")
            response = client.get("/api/runs/proof/papers/0/pdf")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, original)
            self.assertEqual(client.get("/api/runs/proof/papers/-1/pdf").status_code, 404)
            self.assertEqual(client.get("/api/runs/proof/papers/5/pdf").status_code, 404)
            path.write_bytes(b"%PDF modified")
            self.assertEqual(client.get("/api/runs/proof/papers/0/pdf").status_code, 409)
            doc.pdf_path = str(Path(tmp) / "outside.pdf")
            record.write_text(RunResult(run_id="proof", topic="test", mock=False, papers=[doc]).model_dump_json(), encoding="utf-8")
            self.assertEqual(client.get("/api/runs/proof/papers/0/pdf").status_code, 404)


if __name__ == "__main__":
    unittest.main()
