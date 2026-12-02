"""Topic screening and type-aware extraction: all model/provider calls are mocked."""
import asyncio
import importlib
from datetime import date
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import config
import executor
import perf
import sources
import synth
from schema import CellEvidence, ExtractedField, Metric, Paper, PaperStatus, TableRow
from tools.cell_evidence import verify_cells
from tools.comparisons import compare_metrics
from tools.paper_profile import classify, missing_reasons
from tools.relevance import Gate, conjunctive_query
from tools.targeted_extraction import passages
from tools.parse_sections import split_sections

extract = importlib.import_module("tools.extract_claims")
search = importlib.import_module("tools.search_papers")

QUERIES = ["artificial intelligence visual analysis", "AI visual analytics", "deep learning visual analysis"]
RESULT = "We evaluate on VisualBench. Our model achieves 91.2 accuracy on VisualBench."


def doc(title="Visual analytics with neural networks"):
    return Paper(paper_id="p", title=title, status=PaperStatus.FETCHED, year=date.today().year)


def original():
    return {"paper_type": "empirical", "method": "Neural model", "dataset": "VisualBench",
            "field_evidence": {"dataset": {"quote": "We evaluate on VisualBench."}},
            "metrics": [{"name": "accuracy", "value": "91.2", "dataset": "VisualBench",
                         "result_origin": "own_experiment", "evidence": {"quote": RESULT},
                         "origin_evidence": {"quote": RESULT}}]}


class Screening(unittest.TestCase):
    def test_screenshot_agi_and_healthcare_noise_dropped(self):
        gate = Gate(QUERIES, "人工智能在视觉分析的应用")
        for title in ["The Artificial Scientist: Logicist, Emergentist and Universalist Approaches to Artificial General Intelligence",
                      "Compression, The Fermi Paradox and Artificial Super-Intelligence",
                      "Creative Problem Solving in Artificially Intelligent Agents: A Survey and Framework",
                      "A Review on Explainable Artificial Intelligence for Healthcare: Why, How, and When?"]:
            self.assertTrue(gate.reason(title, "A discussion of artificial intelligence."), title)
        self.assertFalse(gate.reason("Visual analytics with deep learning", "We evaluate neural methods."))

    def test_ai_alone_or_visual_only_does_not_satisfy_joint_focus(self):
        gate = Gate(QUERIES)
        self.assertTrue(gate.reason("Artificial intelligence", ""))
        self.assertTrue(gate.reason("Visual analytics", "Human interaction techniques."))
        self.assertFalse(gate.reason("Image analysis", "Our deep learning methods are evaluated."))

    def test_specific_qualifier_is_not_erased_by_focus_alias(self):
        gate = Gate(["retrieval augmented generation chunking"])
        self.assertTrue(gate.reason("Retrieval augmented generation", ""))
        self.assertFalse(gate.reason("RAG chunking methods", ""))
        self.assertIn('AND all:"chunking"', conjunctive_query("retrieval augmented generation chunking"))

    def test_incidental_bibliometric_use_does_not_count_as_technical_application(self):
        title = "Artificial intelligence and tobacco use: A bibliometric analysis"
        abstract = "We use visual analysis to map AI publication trends."
        self.assertTrue(Gate(QUERIES).reason(title, abstract))
        self.assertFalse(Gate(["AI visual analysis bibliometric"]).reason(title, abstract))
        self.assertTrue(Gate(QUERIES).reason("Visual analysis of AI in medicine", "We use CiteSpace for bibliometric mapping."))
        self.assertTrue(Gate(QUERIES).reason("AI Visual Analysis Based on Literature", ""))

    def test_conversational_agents_and_specific_neural_methods_keep_ai_association(self):
        gate = Gate(QUERIES)
        self.assertFalse(gate.reason("Conversational Visual Analytics Agents", ""))
        self.assertFalse(gate.reason("VideoMAE for visual analytics in CCTV surveillance", ""))

    def test_full_metadata_abstract_preserves_late_experimental_signals(self):
        abstract = "Background information. " * 40 + "We evaluate our model for visual analytics using deep learning."
        inverted = {}
        for i, word in enumerate(abstract.split()):
            inverted.setdefault(word, []).append(i)
        item = sources._openalex_item({"id": "https://openalex.org/W1", "title": "A new technique", "abstract_inverted_index": inverted})
        self.assertGreater(len(item["abstract"]), 400)
        self.assertFalse(Gate(QUERIES).reason(item["title"], item["abstract"]))
        self.assertEqual(classify(item["title"], item["abstract"])[0], "empirical")

    def test_arxiv_fallback_uses_and_between_concepts(self):
        self.assertIn('all:"delgocitinib" AND all:"synthesis"', conjunctive_query("delgocitinib synthesis"))
        fallback = conjunctive_query(QUERIES[0])
        self.assertIn(" OR ", fallback)
        self.assertIn(" AND ", fallback)
        self.assertEqual(conjunctive_query('ti:"visual analytics"'), 'ti:"visual analytics"')

    def test_conservative_paper_type_classification(self):
        self.assertEqual(classify("Visual analytics: A Survey")[0], "survey")
        self.assertEqual(classify("A theoretical perspective on AI")[0], "theory")
        self.assertEqual(classify("VisualBench: A benchmark", "We release a new benchmark.")[0], "dataset")
        self.assertEqual(classify("Visual analytics", "We evaluate our model.")[0], "empirical")
        self.assertEqual(classify("An ambiguous title")[0], "unknown")

    def test_nonstandard_experiment_sections_are_detected(self):
        parts = split_sections(["2 Materials and Methods\nWe collect observations.\n3 Experimental Evaluation\nWe test our approach."])
        self.assertEqual([s["name"] for s in parts], ["Method", "Experiments"])


class RankedSearch(unittest.IsolatedAsyncioTestCase):
    async def test_oversampling_filtering_and_empirical_priority_before_truncation(self):
        papers = [doc("A survey of neural visual analytics"),
                  doc("Neural visual analytics: experiments show improvements"),
                  doc("Artificial general intelligence")]
        for i, p in enumerate(papers):
            p.paper_id = str(i)
        provider = AsyncMock(return_value=papers)
        with tempfile.TemporaryDirectory() as tmp, patch.object(config, "SEARCH_DIR", Path(tmp)), \
             patch.object(config, "llm_ready", return_value=False), patch.object(search, "_query_arxiv", provider), \
             patch.object(sources, "openalex_search", AsyncMock(return_value=([], None))), \
             patch.object(sources, "europepmc_search", AsyncMock(return_value=([], None))), perf.scope() as timing:
            found, _ = await search.search_papers(QUERIES, topic="人工智能在视觉分析的应用", mode="empirical", limit=1)
        self.assertEqual(found[0].paper_id, "1")
        self.assertGreater(provider.call_args.args[1], 1)
        stats = timing.records[-1]
        self.assertEqual((stats["candidates"], stats["kept"], stats["selected"]), (3, 2, 1))
        self.assertTrue(stats["excluded"][0]["reason"])

    async def test_underfilled_results_do_not_restore_noise(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(config, "SEARCH_DIR", Path(tmp)), \
             patch.object(config, "llm_ready", return_value=False), \
             patch.object(search, "_query_arxiv", AsyncMock(return_value=[doc(), Paper(paper_id="bad", title="AI discussion")])), \
             patch.object(sources, "openalex_search", AsyncMock(return_value=([], None))), \
             patch.object(sources, "europepmc_search", AsyncMock(return_value=([], None))):
            found, note = await search.search_papers(QUERIES, limit=5)
        self.assertEqual(len(found), 1)
        self.assertIn("不足 5 篇", note)


class TargetedExtraction(unittest.IsolatedAsyncioTestCase):
    def sections(self):
        return [{"name": "Method", "page": 1, "text": "Uninformative setup. " * 500}]

    async def test_late_results_receive_exactly_one_supplement(self):
        pages = [self.sections()[0]["text"], "Background. " * 800, "Table 4.\n" + RESULT]
        call = AsyncMock(side_effect=[{"method": "Neural model"}, original()])
        with patch.object(extract.llm, "chat_json", call), perf.scope() as timing:
            field, _, _ = await extract.extract_claims(doc(), self.sections(), pages=pages)
        self.assertEqual(call.await_count, 2)
        self.assertNotIn(RESULT, call.call_args_list[0].args[1])
        self.assertIn(RESULT, call.call_args_list[1].args[1])
        self.assertEqual(call.call_args_list[1].kwargs["retries"], 0)
        self.assertEqual(field.supplement_status, "completed")
        self.assertEqual(field.targeted_passages[0]["page"], 3)
        self.assertEqual(field.metrics[0].result_origin, "own_experiment")
        self.assertEqual(field.metrics[0].evidence.page, 3)
        self.assertTrue(field.complete)
        self.assertEqual(timing.records[0]["stage"], "targeted_extraction")

    async def test_supplement_failure_preserves_initial_fields(self):
        call = AsyncMock(side_effect=[{"method": "Keep this"}, RuntimeError("provider unavailable")])
        with patch.object(extract.llm, "chat_json", call):
            field, _, _ = await extract.extract_claims(doc(), self.sections(), pages=[RESULT])
        self.assertEqual(field.method, "Keep this")
        self.assertEqual(field.supplement_status, "failed")
        self.assertEqual(field.missing_reasons["dataset"].code, "targeted_failed")
        self.assertEqual(call.await_count, 2)

    async def test_abstract_never_triggers_supplement(self):
        call = AsyncMock(return_value={})
        with patch.object(extract.llm, "chat_json", call):
            field, _, _ = await extract.extract_claims(doc(), [], pages=[RESULT], from_abstract=True)
        self.assertEqual(call.await_count, 0)
        self.assertEqual(field.missing_reasons["dataset"].code, "abstract_only")

    async def test_retry_does_not_repeat_targeted_call(self):
        call = AsyncMock(return_value={"method": "Initial"})
        with patch.object(extract.llm, "chat_json", call):
            await extract.extract_claims(doc(), self.sections(), pages=[RESULT], allow_supplement=False)
        self.assertEqual(call.await_count, 1)

    async def test_complete_first_pass_avoids_supplement(self):
        data = original()
        # "Complete" now includes the location/condition gaps targeted by the
        # supplement; raw field presence alone no longer suppresses that step.
        data["field_evidence"]["method"] = {"quote": RESULT}
        values = {"dataset": "VisualBench", "split": "test", "protocol": "held-out", "metric_definition": "accuracy", "setting": "zero-shot", "unit": "percent"}
        conditions = "We evaluate on the VisualBench test split using held-out accuracy in the zero-shot setting, in percent."
        data["metrics"][0].update(values)
        data["metrics"][0]["context_evidence"] = {name: {"quote": conditions} for name in values}
        call = AsyncMock(return_value=data)
        with patch.object(extract.llm, "chat_json", call):
            field, _, _ = await extract.extract_claims(doc(), [{"name": "Results", "page": 1, "text": RESULT + conditions}], pages=[RESULT, conditions])
        self.assertEqual(call.await_count, 1)
        self.assertEqual(field.supplement_status, "not_needed")

    def test_no_reference_only_or_already_seen_passage(self):
        context, audit = passages(["References\nSmith et al. Dataset and experimental review. " * 20], [], "")
        self.assertEqual((context, audit), ("", []))
        context, _ = passages([RESULT], [], RESULT)
        self.assertEqual(context, "")

    def test_passage_budget_and_page_diversity(self):
        pages = [RESULT * 100, "Table 2. The accuracy is 85.2. " * 100]
        _, audit = passages(pages, [], "", budget=2500)
        self.assertEqual({p["page"] for p in audit}, {1, 2})
        self.assertLessEqual(sum(p["chars"] for p in audit), 2500)

    def test_proven_origin_updates_unknown_without_duplicating_metric(self):
        first, _ = extract._to_models(doc(), original(), "full_text")
        first.metrics[0].result_origin = "unknown"
        second, _ = extract._to_models(doc(), original(), "full_text")
        verify_cells(second, doc(), [RESULT])
        extract._merge_supplement(first, second)
        self.assertEqual(len(first.metrics), 1)
        self.assertEqual(first.metrics[0].result_origin, "own_experiment")


class OriginAndMissing(unittest.TestCase):
    def test_generic_located_quote_cannot_prove_authorship(self):
        raw = original()
        raw["metrics"][0]["origin_evidence"]["quote"] = "Accuracy improves over previous work."
        field, _ = extract._to_models(doc(), raw, "full_text")
        verify_cells(field, doc(), [RESULT, raw["metrics"][0]["origin_evidence"]["quote"]])
        self.assertEqual(field.metrics[0].result_origin, "unknown")
        self.assertEqual(field.missing_reasons["metrics"].code, "origin_unconfirmed")

    def test_cited_result_cannot_be_promoted_to_own_experiment(self):
        raw = original()
        quote = "We report that Smith et al. [12] achieved 91.2 accuracy."
        raw["metrics"][0]["origin_evidence"]["quote"] = quote
        field, _ = extract._to_models(doc(), raw, "full_text")
        verify_cells(field, doc(), [RESULT, quote])
        self.assertEqual(field.metrics[0].result_origin, "cited_work")

    def test_first_person_statement_must_link_to_the_metric_or_dataset(self):
        raw = original()
        raw["metrics"][0]["origin_evidence"]["quote"] = "We propose an unrelated conceptual framework."
        field, _ = extract._to_models(doc(), raw, "full_text")
        verify_cells(field, doc(), [RESULT, raw["metrics"][0]["origin_evidence"]["quote"]])
        self.assertEqual(field.metrics[0].result_origin, "unknown")

    def test_parse_failure_explains_abstract_fallback(self):
        paper = doc()
        paper.status = PaperStatus.PARSE_FAILED
        field = ExtractedField(paper_id="p", source="abstract")
        verify_cells(field, paper, None)
        self.assertEqual(field.missing_reasons["dataset"].code, "parse_failed")
        self.assertIn("解析未成功", field.missing_reasons["dataset"].message)

    def test_cited_and_unknown_values_block_direct_comparison(self):
        for origin in ("cited_work", "unknown"):
            metric = Metric(name="accuracy", value="91.2", result_origin=origin)
            rows = [TableRow(paper_id=str(i), title="Study", metrics=[metric]) for i in range(2)]
            check = compare_metrics(rows)[0]
            self.assertEqual(check.status, "needs_review")
            self.assertIn("归属未确认", "".join(check.reasons))

    def test_survey_numbers_do_not_create_experimental_comparisons_or_gaps(self):
        field, _ = extract._to_models(doc("Visual analytics: A Survey"), original(), "full_text")
        verify_cells(field, doc(), [RESULT])
        self.assertEqual(field.paper_type, "survey")
        self.assertEqual(field.metrics[0].result_origin, "unknown")
        row = TableRow(paper_id="p", title="A Survey", paper_type="survey", metrics=field.metrics)
        self.assertFalse(compare_metrics([row, row]))
        jd = synth._rules("visual analytics", [row], [])
        self.assertFalse(any("未同时抽取到" in gap for gap in jd.gaps))
        self.assertIn("引文检索", jd.research_ideas[0].question)

    def test_reason_codes_do_not_claim_authors_reported_nothing(self):
        for status, code in [("completed", "context_incomplete"), ("no_passages", "no_target_passages"), ("failed", "targeted_failed")]:
            field = ExtractedField(paper_id="p", supplement_status=status)
            missing_reasons(field)
            self.assertEqual(field.missing_reasons["dataset"].code, code)
        survey = ExtractedField(paper_id="p", paper_type="survey")
        missing_reasons(survey)
        self.assertEqual(survey.missing_reasons["metrics"].code, "paper_type_background")

    def test_background_not_counted_as_failed_experimental_extraction(self):
        state = executor.State(topic="AI", mock=True, inject_fault=False, papers=[doc("A Survey")])
        state.fields["p"] = ExtractedField(paper_id="p", paper_type="survey")
        metric = executor._metrics(state, 1)
        self.assertEqual((metric.field_papers_total, metric.background_papers), (0, 1))

    def test_malformed_literature_dataset_does_not_become_character_list(self):
        field, _ = extract._to_models(doc(), {"literature_datasets": "VisualBench"}, "full_text")
        self.assertEqual(field.literature_datasets, [])
        field, _ = extract._to_models(doc(), {"paper_type": [], "metrics": [{"name": "EM", "value": "80", "result_origin": []}]}, "full_text")
        self.assertEqual(field.metrics[0].result_origin, "unknown")
