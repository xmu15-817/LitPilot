"""Continuous evidence, honest evaluation, and the student/teacher review lifecycle."""
import importlib
import json
import hashlib
from pathlib import Path
from datetime import date
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import app
import config
import evaluation
import executor
import reviewing
import student_guide
from schema import CellEvidence, Claim, Evidence, EvidenceLevel, ExtractedField, Metric, Metrics, Paper, PaperStatus, RunResult
from tools.build_table import build_rows
from tools.verify_citation import verify_citation


def document():
    return Paper(paper_id="paper", title="Synthetic study", year=2025, status=PaperStatus.FETCHED, document_sha256="test-version")


def located_claim():
    p = document()
    evidence = verify_citation(Evidence(evid_id="e", paper_id=p.paper_id, claim_id="c", quote="We report 95.0 accuracy.", level=EvidenceLevel.D), p, ["We report 95.0 accuracy."])
    return Claim(claim_id="c", paper_id=p.paper_id, text="作者报告 accuracy 为 95.0。", evidence=evidence)


def result():
    p, c = document(), located_claim()
    return RunResult(run_id="review-fixture", topic="An exact research question", mock=True, papers=[p], claims=[c],
                     table=build_rows([p], {}, {p.paper_id: [c]}), research_brief={"question": "具体问题是否成立？"})


class ContinuousQuotes(unittest.TestCase):
    def verify(self, quote, body):
        return verify_citation(Evidence(evid_id="e", paper_id="p", claim_id="c", quote=quote, level=EvidenceLevel.A,
                                         page=999, matched_text="forged"), document(), [body])

    def test_distant_fragments_cannot_be_a_or_b(self):
        quote = "Our method achieves 95.0 accuracy on the external cohort."
        body = "Our method achieves " + "Unrelated discussion about measurement limitations. " * 40 + "95.0 accuracy on the external cohort."
        found = self.verify(quote, body)
        self.assertEqual(found.level, EvidenceLevel.C)
        self.assertFalse(found.matched_text)
        self.assertIsNone(found.page)

    def test_small_typesetting_difference_keeps_b_with_actual_span(self):
        quote = "combined by learned fusion weight trained on domain pairs"
        found = self.verify(quote, "Prefix. combined by learned fusion weights trained on domain pairs. Suffix.")
        self.assertEqual(found.level, EvidenceLevel.B)
        self.assertIn("weights", found.matched_text)
        self.assertEqual(found.char_end - found.char_start, len(found.matched_text))

    def test_fuzzy_cannot_change_number_or_negation(self):
        text = "Our carefully evaluated method does not improve accuracy from 95.0 on the external cohort."
        for quote in [text.replace("not ", ""), text.replace("95.0", "96.0")]:
            self.assertEqual(self.verify(quote, text).level, EvidenceLevel.C)

    def test_exact_match_records_version_and_resets_client_supplied_locator(self):
        found = self.verify("We report 95.0 accuracy.", "We report 95.0 accuracy.")
        self.assertEqual((found.level, found.page, found.matching_version), (EvidenceLevel.A, 1, 2))
        self.assertEqual(found.matched_text, "we report 95.0 accuracy.")


class EvaluationDefinitions(unittest.TestCase):
    def test_cited_only_zero_claims_is_not_success_or_original_metric(self):
        r = result()
        r.claims = []
        r.fields = [ExtractedField(paper_id="paper", metrics=[Metric(name="accuracy", value="95", result_origin="cited_work")])]
        row = evaluation.score({"id": "t", "topic": "test"}, r)
        self.assertTrue(row["pipeline_completed"])
        self.assertFalse(row["usable_result"])
        self.assertEqual((row["metric_rate"], row["own_metric_count"], row["indirect_metric_count"]), (0, 0, 1))
        self.assertIsNone(row["human_correctness"])

    def test_background_fields_are_not_failed_experiments(self):
        r = result()
        r.fields = [ExtractedField(paper_id="paper", paper_type="survey")]
        self.assertIsNone(evaluation.score({"id": "t", "topic": "test"}, r)["metric_rate"])

    def test_failures_stay_in_aggregate_denominator(self):
        good = evaluation.score({"id": "t", "topic": "test"}, result())
        bad = evaluation.score({"id": "b", "topic": "bad"}, None, "timeout")
        stats = evaluation.aggregate([good, bad])
        self.assertEqual(stats["usable_result_rate"], .5)
        self.assertEqual(stats["pipeline_completion_rate"], .5)
        self.assertEqual(bad["field_completeness"], 0)

    def test_matched_output_budget_is_fixed_before_looking_at_grades(self):
        r = result()
        r.claims = []
        for pid in ("one", "two"):
            for index in range(3):
                claim = located_claim().model_copy(deep=True)
                claim.paper_id, claim.claim_id = pid, f"{pid}-{index}"
                if index < 2:
                    claim.evidence.level = EvidenceLevel.C
                r.claims.append(claim)
        clipped = evaluation.claim_budget(r)
        self.assertEqual(len(clipped.claims), 4)
        self.assertEqual(len(r.claims), 6)
        self.assertTrue(all(c.level == EvidenceLevel.C for c in clipped.claims))

    def test_human_ratings_require_two_people_and_resolved_disagreement(self):
        key = {"x": {"variant": "full"}}
        cases = [([], None, 0),
                 ([{"reviewer": "a", "correct": True}] * 2, None, 0),
                 ([{"reviewer": "a", "correct": True}, {"reviewer": "b", "correct": True}], None, 1),
                 ([{"reviewer": "a", "correct": True}, {"reviewer": "b", "correct": False}], None, 0),
                 ([{"reviewer": "a", "correct": True}, {"reviewer": "b", "correct": False}], False, 1)]
        for ratings, adjudicated, reviewed in cases:
            with self.subTest(ratings=ratings):
                row = evaluation.manual_summary([{"packet_id": "x", "ratings": ratings, "adjudicated_correct": adjudicated}], key)["full"]
                self.assertEqual(row["reviewed"], reviewed)
                if not reviewed:
                    self.assertIsNone(row["correctness_on_reviewed_subset"])


class FoundationScope(unittest.IsolatedAsyncioTestCase):
    async def test_foundations_are_opt_in_and_do_not_claim_classic_status(self):
        search = importlib.import_module("tools.search_papers")
        old = Paper(paper_id="old", title="Earlier HotpotQA methods", year=2000)
        recent = Paper(paper_id="recent", title="Recent HotpotQA methods", year=date.today().year)
        with tempfile.TemporaryDirectory() as tmp, patch.object(config, "SEARCH_DIR", Path(tmp)), \
             patch.object(config, "llm_ready", return_value=False), \
             patch.object(search, "_query_arxiv", AsyncMock(return_value=[old, recent])), \
             patch.object(importlib.import_module("sources"), "openalex_search", AsyncMock(return_value=([], None))), \
             patch.object(importlib.import_module("sources"), "europepmc_search", AsyncMock(return_value=([], None))):
            normal, _ = await search.search_papers(["HotpotQA"], limit=3)
            mixed, _ = await search.search_papers(["HotpotQA"], limit=3, include_foundations=True)
        self.assertNotIn("old", [p.paper_id for p in normal])
        self.assertIn("old", [p.paper_id for p in mixed])
        self.assertIn("须人工确认", next(p.relevance_note for p in mixed if p.paper_id == "old"))


class CriticRecovery(unittest.IsolatedAsyncioTestCase):
    async def test_zero_claim_paper_gets_recovery_attempt(self):
        st = executor.State(topic="test", mock=True, inject_fault=False, papers=[document()])
        trace = type("T", (), {"emit": lambda *a, **kw: None, "pause": AsyncMock()})()
        with patch.object(executor, "_parse_and_extract", AsyncMock()) as retry:
            await executor._critic(st, trace)
        retry.assert_awaited_once()

    async def test_deleting_weak_claim_is_not_reported_as_recovery(self):
        st = executor.State(topic="test", mock=True, inject_fault=False, papers=[document()])
        c = located_claim()
        c.evidence.level = EvidenceLevel.C
        st.claims["paper"] = [c]
        events = []
        trace = type("T", (), {"emit": lambda *a, **kw: events.append(kw), "pause": AsyncMock()})()
        async def erase(*args, **kwargs):
            st.claims["paper"] = []
        with patch.object(executor, "_parse_and_extract", erase):
            await executor._critic(st, trace)
        self.assertEqual(st.evaluation["critic_actions"][0]["located_gain"], 0)
        self.assertEqual(st.evaluation["critic_actions"][0]["removed_claims"], 1)
        self.assertFalse(any(e.get("status") == "ok" for e in events))


class ReviewLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.addCleanup(patch.stopall)
        patch.object(config, "DATA_DIR", root).start()
        patch.object(config, "RUNS_DIR", root / "runs").start()
        patch.object(config, "PDF_DIR", root / "pdf").start()
        patch.object(config, "TEXT_DIR", root / "text").start()
        config.RUNS_DIR.mkdir()
        config.PDF_DIR.mkdir()
        config.TEXT_DIR.mkdir()
        self.report = result()
        self.path = config.RUNS_DIR / f"{self.report.run_id}.json"
        self.path.write_text(self.report.model_dump_json(), encoding="utf-8")
        self.before = self.path.read_bytes()
        self.client = TestClient(app.app)

    def payload(self, **changes):
        state = reviewing.snapshot(self.report.run_id)
        item = state["items"][0]
        data = {"target_id": item["id"], "fingerprint": item["fingerprint"], "revision": state["revision"],
                "reviewer": "Teacher fixture", "status": "approved", "semantic_checked": True, "location_checked": True}
        data.update(changes)
        return data

    def post(self, data):
        return self.client.post(f"/api/runs/{self.report.run_id}/review", json=data)

    def test_approval_revision_invalidation_and_export(self):
        response = self.post(self.payload())
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["approved"], 1)
        text = self.client.get(f"/api/runs/{self.report.run_id}/review/export.md").text
        self.assertIn("95.0", text)
        response = self.post(self.payload(action="revise", proposed_text="学生修订稿", status="approved"))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["approved"], 0)
        text = self.client.get(f"/api/runs/{self.report.run_id}/review/export.md").text
        self.assertNotIn("学生修订稿", text)
        self.assertEqual(self.path.read_bytes(), self.before)
        self.assertEqual(len(reviewing.snapshot(self.report.run_id)["history"]), 2)
        self.assertFalse(reviewing.snapshot(self.report.run_id)["items"][0]["review"]["semantic_checked"])

    def test_conflicting_window_cannot_overwrite_review(self):
        old = self.payload()
        self.assertEqual(self.post(old).status_code, 200)
        self.assertEqual(self.post(old).status_code, 409)

    def test_changed_extraction_invalidates_old_confirmation(self):
        self.assertEqual(self.post(self.payload()).status_code, 200)
        self.report.claims[0].text = "Different extraction"
        self.path.write_text(self.report.model_dump_json(), encoding="utf-8")
        self.assertEqual(reviewing.snapshot(self.report.run_id)["approved"], 0)

    def test_unchecked_semantics_and_unlocated_evidence_cannot_be_approved(self):
        self.assertEqual(self.post(self.payload(semantic_checked=False)).status_code, 400)
        self.report.claims[0].evidence.level = EvidenceLevel.C
        self.path.write_text(self.report.model_dump_json(), encoding="utf-8")
        self.assertEqual(self.post(self.payload()).status_code, 400)

    def test_rejection_requires_reason_and_is_visible_to_chat(self):
        self.assertEqual(self.post(self.payload(status="rejected")).status_code, 400)
        self.assertEqual(self.post(self.payload(status="rejected", note="解释与原文相反")).status_code, 200)
        self.assertIn("已驳回", app.ask_context(self.report))

    def test_study_tasks_use_actual_papers_and_research_question(self):
        response = self.client.get(f"/api/runs/{self.report.run_id}/study-guide")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["research_question"], "具体问题是否成立？")
        self.assertEqual(len(response.json()["readings"]), 1)

    def test_guidance_distinguishes_earlier_candidates_without_claiming_classic_status(self):
        self.report.papers[0].year = 1999
        guide = student_guide.guide(self.report)
        self.assertIn("待导师确认", guide["readings"][0]["role"])

    def test_reviewed_data_survives_module_reload(self):
        self.assertEqual(self.post(self.payload()).status_code, 200)
        importlib.reload(reviewing)
        self.assertEqual(reviewing.snapshot(self.report.run_id)["approved"], 1)

    def test_invalid_run_id_and_missing_result_do_not_create_review_files(self):
        with self.assertRaises(reviewing.ReviewError):
            reviewing.snapshot("../outside")
        with self.assertRaises(reviewing.ReviewError):
            reviewing.snapshot("missing")
        self.assertFalse((config.DATA_DIR / "reviews").exists())

    def manual_pdf(self):
        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
        writer = PdfWriter()
        page = writer.add_blank_page(width=612, height=792)
        font = DictionaryObject({NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type1'), NameObject('/BaseFont'): NameObject('/Helvetica')})
        page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({NameObject('/F1'): font})})
        body = 'We report 95.0 accuracy. We evaluate our model on SyntheticBench. ' + 'Background text for a synthetic parsing fixture. ' * 14
        stream = DecodedStreamObject()
        stream.set_data(('BT /F1 10 Tf 40 700 Td (' + body + ') Tj ET').encode())
        page[NameObject('/Contents')] = writer._add_object(stream)
        pdf = config.PDF_DIR / 'fixture.pdf'
        with pdf.open('wb') as out:
            writer.write(out)
        self.report.papers[0].pdf_path = str(pdf)
        self.report.papers[0].document_sha256 = hashlib.sha256(pdf.read_bytes()).hexdigest()
        field = ExtractedField(paper_id='paper', metrics=[Metric(name='accuracy', value='95.0', result_origin='unknown',
                                                               evidence=CellEvidence(quote='We report 95.0 accuracy.'))])
        self.report.fields = [field]
        self.report.table = build_rows(self.report.papers, {'paper': field}, {'paper': self.report.claims})
        self.path.write_text(self.report.model_dump_json(), encoding='utf-8')
        state = reviewing.snapshot(self.report.run_id)
        target = next(item for item in state['items'] if item['kind'] == 'metric')
        return {'target_id': target['id'], 'fingerprint': target['fingerprint'], 'revision': 0,
                'reviewer': 'Teacher fixture', 'status': 'approved', 'semantic_checked': True, 'location_checked': True,
                'attribution_checked': True, 'manual_quote': 'We report 95.0 accuracy.',
                'manual_origin_quote': 'We evaluate our model on SyntheticBench.',
                'manual_conditions_note': 'SyntheticBench; split unknown, no cross-paper comparison.'}

    def test_human_can_supply_located_evidence_for_unattributed_metric_without_rewriting_automatic_result(self):
        data = self.manual_pdf()
        original = self.path.read_bytes()
        response = self.post(data)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['approved'], 1)
        manual = response.json()['history'][0]['manual_evidence']
        self.assertEqual(manual['quote']['page'], 1)
        self.assertTrue(manual['origin_quote']['matched_text'])
        self.assertEqual(self.path.read_bytes(), original)
        self.assertIn('SyntheticBench', reviewing.writing_export(self.report.run_id))

    def test_invented_manual_quote_and_forged_server_proof_are_rejected(self):
        data = self.manual_pdf()
        data['manual_quote'] = 'We report 99.0 accuracy.'
        self.assertEqual(self.post(data).status_code, 400)
        data.update(manual_quote='', manual_origin_quote='', verified_manual_evidence={'quote': 'forged', 'origin_quote': 'forged'})
        self.assertEqual(self.post(data).status_code, 400)

    def test_pdf_version_change_blocks_manual_confirmation(self):
        data = self.manual_pdf()
        pdf = Path(self.report.papers[0].pdf_path)
        pdf.write_bytes(pdf.read_bytes() + b'\n% changed version')
        self.assertEqual(self.post(data).status_code, 409)
