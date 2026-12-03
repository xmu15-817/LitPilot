"""Scope changes are explicit, incremental and never broaden original evidence."""
import asyncio
import importlib
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from contextlib import ExitStack

from fastapi.testclient import TestClient
import app
import config
import executor
import exploration
import planner
import recovery
import reviewing
import trace
from schema import Paper, PaperStatus, RunResult, ExtractedField
from tools.base import ToolError
from tools.relevance import Gate, conjunctive_query
from tools.query_syntax import normalize_query, parse

QUERY = '("autonomous driving" OR "self-driving cars" OR "intelligent driving") AND ("artificial intelligence" OR "machine learning")'


class BooleanQueries(unittest.TestCase):
    def test_known_focuses_inside_or_and_plain_alternatives(self):
        gate = Gate(['("object detection" OR "image classification")', 'visual analytics'])
        for title in ('Object detection in tunnels', 'Image classification', 'Visual analytics'):
            self.assertFalse(gate.reason(title, ''))
        self.assertTrue(gate.reason('Satellite communication', ''))

    def test_synonym_alternatives_are_not_all_required(self):
        gate = Gate([QUERY], "人工智能在智能驾驶上的应用")
        self.assertFalse(gate.reason('Machine learning for autonomous driving', ''))
        self.assertFalse(gate.reason('Artificial intelligence in self-driving cars', ''))
        self.assertTrue(gate.reason('Artificial intelligence for healthcare', ''))
        converted = conjunctive_query(QUERY)
        self.assertIn(' OR ', converted)
        self.assertIn('all:"autonomous driving"', converted)
        parse(converted)

    def test_negation_and_balanced_long_queries(self):
        gate = Gate(['("autonomous driving" OR "self-driving") AND NOT healthcare'])
        self.assertFalse(gate.reason('Autonomous driving', ''))
        self.assertTrue(gate.reason('Autonomous driving', 'healthcare'))
        long = '(' + ' OR '.join(f'"complete phrase number {i}"' for i in range(20)) + ')'
        self.assertGreater(len(long), 250)
        self.assertEqual(normalize_query(long), long)
        with self.assertRaises(ValueError):
            normalize_query(long[:-2])


class ProviderSyntax(unittest.IsolatedAsyncioTestCase):
    async def test_arxiv_receives_boolean_groups_not_a_quoted_entire_query(self):
        module = importlib.import_module('tools.search_papers')
        client = AsyncMock()
        client.get.return_value = MagicMock(status_code=200, text='<feed xmlns="http://www.w3.org/2005/Atom"/>')
        manager = MagicMock()
        manager.__aenter__ = AsyncMock(return_value=client)
        manager.__aexit__ = AsyncMock(return_value=False)
        with patch.object(module.httpx, 'AsyncClient', return_value=manager):
            await module._query_arxiv(QUERY, 10)
        sent = client.get.call_args.kwargs['params']['search_query']
        self.assertIn(' OR ', sent)
        self.assertNotIn('all:"(', sent)
        parse(sent)

    async def test_planner_and_topic_map_keep_complete_long_queries(self):
        long = '(' + ' OR '.join(f'"autonomous driving term {i}"' for i in range(12)) + ')'
        raw = {'queries': [long], 'topic_map': {'axes': [
            {'label': 'a', 'question': 'first', 'terms': ['driving'], 'query': long},
            {'label': 'b', 'question': 'second', 'terms': ['safety'], 'query': long}]}}
        with patch.object(planner.llm, 'chat_json', AsyncMock(return_value=raw)):
            plan = await planner._llm_queries('driving')
        mapping = exploration.topic_map('driving', plan['queries'], raw['topic_map'])
        self.assertEqual(plan['queries'][0], long)
        self.assertEqual(mapping['axes'][0]['query'], long)


class Diagnosis(unittest.TestCase):
    def test_distinguishes_failures_and_shortfalls(self):
        result = RunResult(run_id='r', topic='driving', mock=True)
        self.assertEqual(recovery.assess(result)['category'], 'no_results')
        self.assertEqual(recovery.assess(result, {'code': 'network', 'reason': 'HTTP 503'})['category'], 'network')
        self.assertEqual(recovery.assess(result, {'code': 'filtered_out', 'reason': '筛除'})['category'], 'filtered_out')
        result.papers = [Paper(paper_id='a', title='Driving', status=PaperStatus.SUMMARY_ONLY)]
        self.assertEqual(recovery.assess(result)['category'], 'fulltext')
        result.papers[0].status = PaperStatus.FETCHED
        self.assertEqual(recovery.assess(result)['category'], 'too_few')
        result.scope_history = [{}, {}, {}]
        self.assertFalse(recovery.assess(result)['can_supplement'])

    def test_doi_dedup_preserves_old_material(self):
        a = Paper(paper_id='old', title='Existing title', doi='10.123/X')
        b = Paper(paper_id='new', title='Different provider title', doi='https://doi.org/10.123/x')
        self.assertEqual(exploration.merge_candidates([a], [b]), [a])


class IncrementalExecution(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.stack = ExitStack(); self.addCleanup(self.stack.close)
        root = Path(self.tmp.name)
        for name in ['DATA_DIR', 'RUNS_DIR', 'PDF_DIR', 'TEXT_DIR']:
            path = root/name; path.mkdir(); self.stack.enter_context(patch.object(config, name, path))
        self.stack.enter_context(patch.object(config, 'llm_ready', return_value=False))
        self.stack.enter_context(patch.object(executor.memory, 'remember', return_value=[]))
        self.stack.enter_context(patch.object(executor.memory, 'related', return_value=[]))
        self.stack.enter_context(patch.object(executor.memory, 'count', return_value=0))
        self.stack.enter_context(patch.object(trace.Trace, 'pause', AsyncMock()))
        self.parent = await executor.execute('parent', 'retrieval augmented generation', mock=True, inject_fault=False, limit=1, enable_critic=False)
        self.original = (config.RUNS_DIR/'parent.json').read_bytes()

    async def test_completed_extraction_is_reused_and_new_papers_are_deduplicated(self):
        import mockdata
        new = next(p for p in mockdata.search('retrieval augmented generation', 5) if p.paper_id != self.parent.papers[0].paper_id)
        read = AsyncMock(wraps=executor._first_pass_paper)
        with patch.object(executor, 'search_papers', AsyncMock(return_value=([self.parent.papers[0], new], 'mock'))), patch.object(executor, '_first_pass_paper', read):
            result = await executor.execute('child', self.parent.topic, mock=True, inject_fault=False, limit=4, previous=self.parent,
                adjustment={'kind': 'years', 'additional_limit': 3}, recent_years=10, enable_critic=False)
        self.assertEqual(len(result.papers), 2)
        self.assertEqual(read.await_count, 1)
        self.assertEqual(result.scope_history[-1]['reused_count'], 1)
        self.assertEqual(result.scope_history[-1]['added_count'], 1)
        self.assertEqual(result.fields[0], self.parent.fields[0])
        self.assertEqual((config.RUNS_DIR/'parent.json').read_bytes(), self.original)

    async def test_failed_supplement_keeps_previous_results(self):
        with patch.object(executor, 'search_papers', AsyncMock(side_effect=ToolError('search_papers', 'HTTP 503', code='network'))):
            result = await executor.execute('failed-child', self.parent.topic, mock=True, inject_fault=False, limit=4, previous=self.parent,
                adjustment={'kind': 'retry'}, enable_critic=False)
        self.assertEqual([p.paper_id for p in result.papers], [p.paper_id for p in self.parent.papers])
        self.assertEqual(result.recovery['category'], 'network')
        self.assertEqual(result.scope_history[-1]['added_count'], 0)

    async def test_human_decision_follows_only_an_unchanged_fingerprint(self):
        state = reviewing.snapshot('parent'); item = next(i for i in state['items'] if i['machine_located'] and i['eligible'] and i['kind'] != 'metric')
        reviewing.save('parent', {'target_id':item['id'], 'fingerprint':item['fingerprint'], 'revision':0,
            'action':'review', 'status':'approved', 'reviewer':'synthetic-test', 'note':'', 'proposed_text':'',
            'semantic_checked':True, 'location_checked':True, 'attribution_checked':False})
        with patch.object(executor, 'search_papers', AsyncMock(return_value=(self.parent.papers, 'mock'))):
            result = await executor.execute('review-child', self.parent.topic, mock=True, inject_fault=False, limit=4,
                previous=self.parent, adjustment={'kind':'years'}, enable_critic=False)
        inherited = reviewing.snapshot(result.run_id)
        self.assertEqual(inherited['approved'],1)
        self.assertEqual(inherited['history'][0]['inherited_from'],'parent')

    async def test_fulltext_retry_does_not_repeat_metadata_search(self):
        with patch.object(executor, 'search_papers', AsyncMock()) as search:
            result = await executor.execute('retry-child',self.parent.topic,mock=True,inject_fault=False,limit=4,
                previous=self.parent,adjustment={'kind':'retry','retry_fulltext':True},enable_critic=False)
        search.assert_not_awaited()
        self.assertEqual(len(result.papers),len(self.parent.papers))

    async def test_pending_retry_reuses_only_finished_extraction_without_search(self):
        import mockdata
        pending = next(p for p in mockdata.search('retrieval augmented generation', 5)
                       if p.paper_id != self.parent.papers[0].paper_id)
        self.parent.papers.append(pending)
        self.parent.fields.append(ExtractedField(paper_id=pending.paper_id, method='partial'))
        read = AsyncMock(wraps=executor._first_pass_paper)
        with patch.object(executor, 'search_papers', AsyncMock()) as search, patch.object(executor, '_first_pass_paper', read):
            result = await executor.execute('pending-child', self.parent.topic, mock=True,
                inject_fault=False, limit=4, previous=self.parent,
                adjustment={'kind':'pending','retry_pending':True}, enable_critic=False)
        search.assert_not_awaited()
        self.assertEqual(read.await_count, 1)
        self.assertEqual(read.call_args.args[2].paper_id, pending.paper_id)
        self.assertEqual(result.scope_history[-1]['reused_count'], 1)
        self.assertEqual(result.scope_history[-1]['added_count'], 0)
        self.assertEqual(set(result.processing_progress['completed_paper_ids']),
                         {p.paper_id for p in self.parent.papers})
        self.assertEqual((config.RUNS_DIR/'parent.json').read_bytes(), self.original)

    async def test_broader_background_does_not_enter_original_conclusions(self):
        new = Paper(paper_id='chemistry', title='Organic synthesis of a chemical compound')
        async def read(st, tr, p, index):
            p.status = PaperStatus.FETCHED
            st.fields[p.paper_id] = ExtractedField(paper_id=p.paper_id, method='Chemical synthesis')
            st.claims[p.paper_id] = []
        with patch.object(executor, 'search_papers', AsyncMock(return_value=([new], 'mock'))), patch.object(executor, '_first_pass_paper', read):
            result = await executor.execute('wide-child', 'information science and chemistry', mock=True, inject_fault=False, limit=4,
                previous=self.parent, adjustment={'kind': 'topic', 'additional_limit': 3}, enable_critic=False)
        self.assertEqual(result.topic, self.parent.topic)
        self.assertEqual(result.paper_scopes['chemistry']['role'], 'background')
        row = next(r for r in result.table if r.paper_id=='chemistry')
        self.assertFalse(row.used_in_conclusion)
        self.assertEqual(row.scope_role, 'background')
        self.assertIn('原题', result.judgement.scope_note)
        self.assertNotIn(new.title, app.ask_context(result))
        later = Paper(paper_id='other', title='Information science and chemistry in organic synthesis')
        with patch.object(executor, 'search_papers', AsyncMock(return_value=([later], 'mock'))), patch.object(executor, '_first_pass_paper', read):
            again = await executor.execute('wide-years', result.search_topic, mock=True, inject_fault=False,
                limit=5, previous=result, adjustment={'kind':'years'}, recent_years=10, enable_critic=False)
        self.assertEqual(again.paper_scopes['other']['role'], 'background')
        self.assertEqual(again.requested_limit, self.parent.requested_limit)


class SupplementAPI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.stack = ExitStack(); self.addCleanup(self.stack.close)
        root = Path(self.tmp.name)
        for name in ['DATA_DIR', 'RUNS_DIR', 'PDF_DIR', 'TEXT_DIR']:
            path = root/name; path.mkdir(); self.stack.enter_context(patch.object(config, name, path))
        self.stack.enter_context(patch.object(app, 'RUNS', {}))
        self.stack.enter_context(patch.object(app, 'SUPPLEMENT_STARTS', {}))
        self.stack.enter_context(patch.object(config, 'RUN_BUDGET', 1000))
        self.stack.enter_context(patch.object(app, '_BUDGET', {'day':'', 'used':0}))
        self.stack.enter_context(patch.object(config, 'llm_ready', return_value=False))
        self.parent = RunResult(run_id='parent-api', topic='自动驾驶中的行人意图预测', mock=True, recent_years=5,
                                search_queries=[QUERY], requested_limit=5)
        self.path=config.RUNS_DIR/'parent-api.json'; self.path.write_text(self.parent.model_dump_json(), encoding='utf-8')
        self.original=self.path.read_bytes()

    def test_explicit_conditions_and_duplicate_requests(self):
        async def execute(run_id, topic, **kwargs):
            await asyncio.sleep(.05)
            return None
        with TestClient(app.app) as client, patch.object(app, 'execute', execute):
            options=client.get('/api/runs/parent-api/recovery').json()
            self.assertEqual(options['proposals']['years'],10)
            self.assertEqual(client.post('/api/runs/parent-api/supplement',json={'kind':'years','recent_years':3,'request_id':'invalid-years'}).status_code,400)
            payload={'kind':'years','recent_years':10,'request_id':'same-operation'}
            first=client.post('/api/runs/parent-api/supplement',json=payload)
            second=client.post('/api/runs/parent-api/supplement',json=payload)
            self.assertEqual(first.status_code,200,first.text)
            self.assertEqual(first.json()['run_id'],second.json()['run_id'])
            self.assertEqual(client.post('/api/runs/parent-api/supplement',json={**payload,'recent_years':20}).status_code,409)
            self.assertEqual(client.post('/api/runs/parent-api/supplement',json={'kind':'keywords','queries':['("broken'],'request_id':'invalid-query'}).status_code,400)
        self.assertEqual(self.path.read_bytes(),self.original)

    def test_maximum_rounds_require_stopping(self):
        self.parent.scope_history=[{}, {}, {}];self.path.write_text(self.parent.model_dump_json(),encoding='utf-8')
        with TestClient(app.app) as client:
            response=client.post('/api/runs/parent-api/supplement',json={'kind':'topic','topic':'智能交通','request_id':'beyond-limit'})
            self.assertEqual(response.status_code,409)
