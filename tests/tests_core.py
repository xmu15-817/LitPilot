"""Contract tests — they run without network, API key, or a browser.

    python -m unittest discover -s tests -v

The point is to lock the things the audit found broken: table fields that used to
be dropped, metric denominators that used to hide failed papers, SSE fan-out, and
the parts of the citation ladder that make "A/B" mean something.
"""

from __future__ import annotations

import asyncio
import shutil
import sys
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.append(str(ROOT / ".packages"))

import config  # noqa: E402
import executor  # noqa: E402
import memory  # noqa: E402
import synth  # noqa: E402
import trace as trace_mod  # noqa: E402
from schema import (  # noqa: E402
    Claim, Evidence, EvidenceLevel, ExtractedField, Metric, Paper, PaperStatus, TableRow,
)
from tools import build_rows  # noqa: E402
from tools.verify_citation import normalize, verify_citation  # noqa: E402


def _tmpdir() -> Path:
    """A scratch dir inside the project: the sandbox allows workspace writes only."""
    base = ROOT / "tests" / ".tmp"
    base.mkdir(parents=True, exist_ok=True)
    p = base / uuid.uuid4().hex
    p.mkdir()
    return p


def _paper(pid: str = "2401.00001", status: PaperStatus = PaperStatus.FETCHED) -> Paper:
    return Paper(paper_id=pid, title="A Paper About Things", year=2024, venue="arXiv",
                 status=status, abstract="abstract text")


def _field(pid: str = "2401.00001", complete: bool = True) -> ExtractedField:
    return ExtractedField(
        paper_id=pid, task="任务", method="方法", dataset="SQuAD",
        metrics=[Metric(name="EM", value="80.1")], baseline="BERT", limitation="只在英文上验证",
        complete=complete,
    )


def _claim(pid: str = "2401.00001", level: EvidenceLevel = EvidenceLevel.A,
           quote: str = "we report 80.1 EM on SQuAD") -> Claim:
    cid = f"{pid}-c1"
    return Claim(
        claim_id=cid, paper_id=pid, text="结论", section="Results",
        evidence=Evidence(evid_id=f"{cid}-e", paper_id=pid, claim_id=cid, quote=quote,
                          level=level),
    )


class TableContract(unittest.TestCase):
    def test_row_keeps_task_limitation_venue(self):
        """Regression: TableRow used to drop these three silently."""
        rows = build_rows([_paper()], {"2401.00001": _field()}, {"2401.00001": [_claim()]})
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.task, "任务")
        self.assertEqual(row.limitation, "只在英文上验证")
        self.assertEqual(row.venue, "arXiv")
        self.assertTrue(row.used_in_conclusion)

    def test_row_without_claims_is_level_d(self):
        """Regression: extraction failed entirely -> no evidence at all, which is D,
        not C (C means 'abstract only', and borrowing it made a dead run look verified)."""
        rows = build_rows([_paper()], {}, {})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].worst_level, EvidenceLevel.D)
        self.assertFalse(rows[0].used_in_conclusion)

    def test_row_roundtrips_through_json(self):
        rows = build_rows([_paper()], {"2401.00001": _field()}, {"2401.00001": [_claim()]})
        again = TableRow.model_validate_json(rows[0].model_dump_json())
        self.assertEqual(again.task, "任务")
        self.assertEqual(again.limitation, "只在英文上验证")


class MetricsContract(unittest.TestCase):
    def _state(self):
        st = executor.State(topic="t", mock=True, inject_fault=False)
        st.papers = [_paper("p1"), _paper("p2", PaperStatus.SUMMARY_ONLY)]
        st.fields = {"p1": _field("p1")}   # p2 produced nothing at all
        st.claims = {"p1": [_claim("p1")]}
        return st

    def test_completeness_counts_papers_that_failed(self):
        """1 complete of 2 candidates = 50%, not 100% of 'extracted' papers."""
        m = executor._metrics(self._state(), 1.0)
        self.assertEqual(m.papers_total, 2)
        self.assertAlmostEqual(m.field_completeness, 0.5)

    def test_ccr_is_reported_with_its_coverage(self):
        m = executor._metrics(self._state(), 1.0)
        self.assertEqual((m.claims_verified, m.claims_total), (1, 1))
        self.assertEqual(m.papers_with_claims, 1)
        self.assertEqual(m.ccr, 1.0)

    def test_pause_time_is_not_billed_as_work(self):
        class FakeTrace:
            paused_s = 2.5

        m = executor._metrics(self._state(), 10.0, FakeTrace())
        self.assertAlmostEqual(m.duration_s, 7.5)
        self.assertAlmostEqual(m.paused_s, 2.5)


class CitationLadder(unittest.TestCase):
    def test_exact_quote_is_level_a(self):
        ev = _claim().evidence
        got = verify_citation(ev, _paper(), ["intro. We report 80.1 EM on SQuAD."])
        self.assertEqual(got.level, EvidenceLevel.A)
        self.assertEqual(got.page, 1)

    def test_normalization_survives_typesetting(self):
        ev = Evidence(evid_id="e", paper_id="p", claim_id="c",
                      quote="state-of-the-art   results", level=EvidenceLevel.C)
        got = verify_citation(ev, _paper(), ["we show state-of-the-art results here"])
        self.assertEqual(got.level, EvidenceLevel.A)

    def test_one_changed_word_is_fuzzy_b_or_c_not_a(self):
        ev = Evidence(evid_id="e", paper_id="p", claim_id="c",
                      quote="we report 80.1 EM on SQuAD today", level=EvidenceLevel.C)
        got = verify_citation(ev, _paper(), ["we report 80.1 EM on SQuAD."])
        self.assertIn(got.level, (EvidenceLevel.B, EvidenceLevel.C))
        self.assertNotEqual(got.level, EvidenceLevel.A)

    def test_missing_quote_is_d(self):
        ev = Evidence(evid_id="e", paper_id="p", claim_id="c", quote="", level=EvidenceLevel.C)
        got = verify_citation(ev, _paper(), ["text"])
        self.assertEqual(got.level, EvidenceLevel.D)
        self.assertIn("未提供引用句", got.note)

    def test_no_full_text_is_c(self):
        ev = _claim().evidence
        got = verify_citation(ev, _paper(status=PaperStatus.SUMMARY_ONLY), None)
        self.assertEqual(got.level, EvidenceLevel.C)

    def test_normalize_is_conservative(self):
        self.assertEqual(normalize("A\u00adB"), "ab")
        self.assertEqual(normalize("co-\noperate"), "cooperate")
        self.assertNotEqual(normalize("don't"), "dont")


class TraceFanout(unittest.TestCase):
    def test_every_subscriber_gets_every_event(self):
        td = _tmpdir()
        old = trace_mod.RUNS_DIR
        trace_mod.RUNS_DIR = td
        try:
            tr = trace_mod.Trace("run-1")
            a, b = tr.subscribe(), tr.subscribe()
            tr.emit("planner", "hello")
            self.assertEqual(a.qsize(), 1)
            self.assertEqual(b.qsize(), 1)
            tr.unsubscribe(a)
            tr.emit("planner", "again")
            self.assertEqual(a.qsize(), 1)
            self.assertEqual(b.qsize(), 2)
            tr.close()
        finally:
            trace_mod.RUNS_DIR = old
            shutil.rmtree(td, ignore_errors=True)

    def test_pause_accumulates(self):
        td = _tmpdir()
        old = trace_mod.RUNS_DIR
        trace_mod.RUNS_DIR = td
        try:
            tr = trace_mod.Trace("run-2")
            asyncio.run(tr.pause(0.01))
            asyncio.run(tr.pause(0.01))
            self.assertAlmostEqual(tr.paused_s, 0.02)
            tr.close()
        finally:
            trace_mod.RUNS_DIR = old
            shutil.rmtree(td, ignore_errors=True)


class SearchWindow(unittest.TestCase):
    def test_cache_key_tracks_the_year_window(self):
        import importlib

        sp = importlib.import_module("tools.search_papers")
        import config

        old = config.RECENT_YEARS
        try:
            config.RECENT_YEARS = 5
            five = sp._cache_path("graph rag")
            config.RECENT_YEARS = 2
            two = sp._cache_path("graph rag")
        finally:
            config.RECENT_YEARS = old
        self.assertNotEqual(five, two)

    def test_multi_word_query_becomes_a_phrase(self):
        """Unquoted arXiv search returns papers that merely contain one word."""
        import importlib

        sp = importlib.import_module("tools.search_papers")
        self.assertEqual(
            sp._arxiv_query_string("retrieval augmented generation"),
            '"retrieval augmented generation"',
        )

    def test_single_word_and_prefixed_queries_are_left_alone(self):
        import importlib

        sp = importlib.import_module("tools.search_papers")
        self.assertEqual(sp._arxiv_query_string("RAG"), "RAG")
        self.assertEqual(sp._arxiv_query_string('"graph rag"'), '"graph rag"')
        self.assertEqual(sp._arxiv_query_string("ti:diffusion"), "ti:diffusion")


class SynthesisRules(unittest.TestCase):
    def test_rules_always_produce_something(self):
        rows = build_rows([_paper()], {"2401.00001": _field()}, {"2401.00001": [_claim()]})
        jd = synth._rules("graph rag", rows, [_claim()])
        self.assertTrue(jd.consensus)
        self.assertTrue(jd.divergence)
        self.assertTrue(jd.gaps)
        self.assertEqual(jd.source, "rule")

    def test_history_block_is_marked_as_non_evidence(self):
        block = synth._history_block([{"title": "Old Work", "year": 2023, "dataset": "SQuAD"}])
        self.assertIn("不得当作证据", block)
        self.assertEqual(synth._history_block([]), "")

    def test_rules_also_produce_specific_inspiration(self):
        rows = build_rows([_paper()], {"2401.00001": _field()}, {"2401.00001": [_claim()]})
        jd = synth._rules("graph rag", rows, [_claim()])
        self.assertTrue(jd.inspiration)
        self.assertLessEqual(len(jd.inspiration), 3)
        # "值得进一步研究"这种空话没有信息量，必须写成能动手的实验
        self.assertFalse(any("值得进一步研究" in s for s in jd.inspiration))


class TopicClusters(unittest.TestCase):
    def test_groups_by_method_keywords(self):
        from schema import TableRow

        rows = [
            TableRow(paper_id="1", title="Chunking for retrieval augmented generation", year=2023),
            TableRow(paper_id="2", title="Reranking for long document QA", year=2024),
            TableRow(paper_id="3", title="A multimodal vision-language benchmark", year=2024),
        ]
        groups = executor._topic_groups(rows)
        labels = {g["label"] for g in groups}
        self.assertIn("检索增强", labels)
        self.assertIn("多模态", labels)


class MemoryRecall(unittest.TestCase):
    def test_related_skips_the_current_run(self):
        td = _tmpdir()
        old = memory.MEM_DIR
        memory.MEM_DIR = td
        try:
            papers = [_paper()]
            fields = {"2401.00001": _field()}
            claims = {"2401.00001": [_claim()]}
            memory.remember("run-a", "graph rag for question answering", papers, fields, claims)
            memory.remember("run-b", "graph rag for question answering", papers, fields, claims)
            hits = memory.related("graph rag for question answering", exclude_run="run-b")
            self.assertEqual(len(hits), 1)
        finally:
            memory.MEM_DIR = old
            shutil.rmtree(td, ignore_errors=True)

    def test_mock_runs_are_not_recalled_as_history(self):
        td = _tmpdir()
        old = memory.MEM_DIR
        memory.MEM_DIR = td
        try:
            papers = [_paper()]
            fields = {"2401.00001": _field()}
            claims = {"2401.00001": [_claim()]}
            memory.remember("smoke-1", "graph rag for question answering",
                            papers, fields, claims, mock=True)
            self.assertEqual(memory.related("graph rag for question answering"), [])
            memory.remember("live-1", "graph rag for question answering", papers, fields, claims)
            hits = memory.related("graph rag for question answering", exclude_run="live-2")
            self.assertEqual(len(hits), 1)
        finally:
            memory.MEM_DIR = old
            shutil.rmtree(td, ignore_errors=True)


class RunIdSafety(unittest.TestCase):
    def test_rejects_traversal(self):
        import app
        from fastapi import HTTPException

        for bad in ["..\\..\\secret", "../../etc/passwd", "..", "a/b", ""]:
            with self.assertRaises(HTTPException):
                app._safe_run_id(bad)

    def test_accepts_real_ids(self):
        import app

        self.assertEqual(app._safe_run_id("20261123-183012-abcd"),
                         "20261123-183012-abcd")
        self.assertEqual(app._safe_run_id("judge-probe"), "judge-probe")


class Pages(unittest.TestCase):
    """前端是两个真页面：/ 开场页、/app 正式页。路由少一个，开场页的入口就点不通。"""

    def test_both_pages_are_routed(self):
        import app

        paths = {getattr(r, "path", "") for r in app.app.routes}
        self.assertIn("/", paths)
        self.assertIn("/app", paths)


class BundleSafety(unittest.TestCase):
    """下载包＝「安装客户端」：只要运行必需的文件，文档与密钥都不能混进去。"""

    def _names(self) -> list[str]:
        import zipbundle

        return [str(p.relative_to(zipbundle.ROOT)).replace("\\", "/")
                for p in zipbundle._iter_files()]

    def test_bundle_has_no_secrets_or_data(self):
        names = self._names()
        self.assertTrue(any(n == "README.md" for n in names))
        self.assertFalse(any(n == ".env" for n in names))
        # 缓存、抓到的 PDF、trace 一律不进——那些是运行时产物，不是代码。
        self.assertFalse(any(n.startswith("data/cache/") or n.startswith("data/runs/")
                             or n.startswith("data/memory/") for n in names))
        self.assertFalse(any(n.startswith("scratch/") for n in names))
        self.assertFalse(any(n.endswith(".pdf") for n in names))

    def test_bundle_keeps_only_what_runs(self):
        names = self._names()
        # 少一个就跑不起来：入口、六工具（verifier 依赖 papercheck）、前端、启动脚本
        for must in ("app.py", "config.py", "executor.py", "schema.py",
                     "web/index.html", "web/app.html", "web/app.js", "web/style.css",
                     "tools/base.py", "tools/papercheck/verify_doi.py",
                     "requirements.txt", "start.bat", ".env.example"):
            self.assertIn(must, names)
        # README 教人跑 `unittest discover -s tests`，所以 tests/ 必须在包里
        self.assertIn("tests/tests_core.py", names)
        # 文档 / 证据 / 旧链路 / 发布脚本都不属于"运行所需"
        for banned in ("docs", "evals", "agent", "static"):
            self.assertFalse(any(n.startswith(banned + "/") for n in names), banned)
        for banned in ("server.py", "start_legacy.bat",
                       "tools/run_eval.py", "tools/run_find_eval.py",
                       "scripts/publish_github.py"):
            self.assertNotIn(banned, names)


class ParseTimeout(unittest.TestCase):
    """一份畸形 PDF 不能把整轮拖死，而且失败必须可见。"""

    def test_hung_parser_raises_tool_error(self):
        import importlib
        import time as time_mod

        import config
        ps = importlib.import_module("tools.parse_sections")
        from tools.base import ToolError

        def _hang(paper, mock):
            time_mod.sleep(1.0)  # 模拟 pypdf 在畸形 PDF 上打转
            return ["x" * 1000]

        paper = Paper(paper_id="p1", title="t", status=PaperStatus.FETCHED, pdf_path="x.pdf")
        old_fn, old_to = ps._read_pages, config.PARSE_TIMEOUT_S
        ps._read_pages, config.PARSE_TIMEOUT_S = _hang, 0.05
        try:
            with self.assertRaises(ToolError) as ctx:
                asyncio.run(ps.parse_sections(paper, mock=False))
            self.assertIn("PDF 解析超过", ctx.exception.reason)
        finally:
            ps._read_pages, config.PARSE_TIMEOUT_S = old_fn, old_to


class Settings(unittest.TestCase):
    """界面里填 key 的那套：写回 .env、热更新、只回显掩码、公网只让本机改。"""

    def test_write_env_keeps_comments_and_replaces_keys(self):
        import config

        d = _tmpdir()
        try:
            env = d / ".env"
            env.write_text(
                "# 顶部注释\nDEEPSEEK_API_KEY=sk-old\nDEEPSEEK_BASE_URL=https://old.example\n# 中间注释\nOTHER=1\n",
                encoding="utf-8",
            )
            config.write_env({"DEEPSEEK_API_KEY": "sk-new", "DEEPSEEK_MODEL": "deepseek-flash"}, path=env)
            text = env.read_text(encoding="utf-8")
            # 注释与无关的键原样保留
            self.assertIn("# 顶部注释", text)
            self.assertIn("# 中间注释", text)
            self.assertIn("OTHER=1", text)
            # 命中的键被替换，没命中的追加，且不出现重复行
            self.assertIn("DEEPSEEK_API_KEY=sk-new", text)
            self.assertIn("DEEPSEEK_BASE_URL=https://old.example", text)
            self.assertIn("DEEPSEEK_MODEL=deepseek-flash", text)
            self.assertEqual(text.count("DEEPSEEK_API_KEY="), 1)
            self.assertNotIn("sk-old", text)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_apply_takes_effect_without_restart(self):
        import os

        import config
        import llm

        with (
            mock.patch.dict(os.environ),
            mock.patch.object(config, "DEEPSEEK_API_KEY", ""),
            mock.patch.object(config, "DEFAULT_MOCK", True),
            mock.patch.object(config, "DEEPSEEK_MODEL", "deepseek-chat"),
            mock.patch.object(config, "_MOCK_ENV", ""),
        ):
            self.assertFalse(config.llm_ready())
            config.apply_llm_settings(api_key="sk-live-1234567890", model="deepseek-flash")
            # 立刻生效：不需要重新 import，也不需要重启进程
            self.assertTrue(config.llm_ready())
            self.assertFalse(config.DEFAULT_MOCK)
            self.assertEqual(llm.targets()[0]["model"], "deepseek-flash")
            self.assertEqual(llm.model_name(), "deepseek-flash")
            self.assertEqual(llm._prices(), llm.PRICES["deepseek-flash"])

    def test_masked_key_never_leaks_the_middle(self):
        import config

        with mock.patch.object(config, "DEEPSEEK_API_KEY", "sk-abcdefghijklmnop1234"):
            hint = config.masked_key()
        self.assertTrue(hint.startswith("sk-abc"))
        self.assertTrue(hint.endswith("1234"))
        self.assertNotIn("defghijklmnop", hint)

    def test_placeholder_key_is_not_a_key(self):
        import config

        self.assertEqual(config._clean_key("sk-在这里填你的key"), "")
        self.assertEqual(config._clean_key("  sk-real-key  "), "sk-real-key")

    def test_base_url_normalized_to_version_level(self):
        """用户粘整条 endpoint 是常态：不收敛就会拼成 .../chat/completions/chat/completions。"""
        import config

        for raw in (
            "https://open.bigmodel.cn/api/paas/v4/chat/completions",
            "https://open.bigmodel.cn/api/paas/v4/chat/completions/",
            "https://open.bigmodel.cn/api/paas/v4/",
            " https://open.bigmodel.cn/api/paas/v4 ",
        ):
            self.assertEqual(config.normalize_base_url(raw), "https://open.bigmodel.cn/api/paas/v4")
        # 已经是 base_url 的不该被改动
        self.assertEqual(config.normalize_base_url("https://api.deepseek.com"), "https://api.deepseek.com")

    def test_connections_group_by_base_url(self):
        """一个 key/base_url 一组：同一地址再保存只更新那组，不新增；删除整组连 key 一起删。"""
        import config

        with (
            mock.patch.object(config, "write_env", lambda *a, **k: None),
            mock.patch.object(config, "CONNECTIONS", []),
        ):
            c = config.upsert_connection(
                base_url="https://open.bigmodel.cn/api/paas/v4/chat/completions",
                api_key="sk-abc123456789",
                model="glm-4-flash",
            )
            # 粘整条 endpoint 也会被收敛成 base_url，并据此取组名
            self.assertEqual(c["id"], "https://open.bigmodel.cn/api/paas/v4")
            self.assertEqual(c["label"], "bigmodel")
            self.assertEqual(config.label_from_base_url("https://api.deepseek.com"), "deepseek")

            config.upsert_connection(base_url=c["id"], api_key="", model="glm-4.5-flash")
            self.assertEqual(len(config.CONNECTIONS), 1, "同一 base_url 不该新增一组")
            self.assertIn("glm-4.5-flash", config.CONNECTIONS[0]["models"])
            self.assertIn("glm-4-flash", config.CONNECTIONS[0]["models"])

            self.assertTrue(config.delete_connection(c["id"]))
            self.assertEqual(config.CONNECTIONS, [])
            self.assertFalse(config.delete_connection(c["id"]))

    def test_active_config_is_adopted_into_connections(self):
        """老版本升级上来时，.env 里的当前配置要先收进连接表，否则配第二家就把它顶掉。"""
        import config

        with (
            mock.patch.object(config, "write_env", lambda *a, **k: None),
            mock.patch.object(config, "CONNECTIONS", []),
            mock.patch.object(config, "DEEPSEEK_API_KEY", "sk-deep-123456789"),
            mock.patch.object(config, "DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1"),
            mock.patch.object(config, "DEEPSEEK_MODEL", "deepseek-chat"),
        ):
            conn = config.adopt_active_connection()
            self.assertIsNotNone(conn)
            self.assertEqual(conn["id"], "https://api.deepseek.com/v1")
            self.assertEqual(conn["label"], "deepseek")
            self.assertIn("deepseek-chat", conn["models"])
            # 幂等：已经收养过就不会再加一条
            self.assertIsNone(config.adopt_active_connection())
            self.assertEqual(len(config.CONNECTIONS), 1)

    def test_resaving_same_provider_keeps_the_chosen_model(self):
        """只换 key 再保存，不该把你选过的模型重置成列表第一个。"""
        import os

        from fastapi.testclient import TestClient
        from unittest.mock import AsyncMock

        import app
        import config
        import llm

        with (
            mock.patch.dict(os.environ),
            mock.patch.object(config, "write_env", lambda *a, **k: None),
            mock.patch.object(config, "CONNECTIONS", []),
            mock.patch.object(config, "DEEPSEEK_API_KEY", "sk-old-123456789"),
            mock.patch.object(config, "DEEPSEEK_BASE_URL", "https://open.bigmodel.cn/api/paas/v4"),
            mock.patch.object(config, "DEEPSEEK_MODEL", "glm-5.3-flashx"),
            mock.patch.object(config, "_MOCK_ENV", ""),
            mock.patch.object(llm, "list_models", AsyncMock(return_value=["glm-4.5", "glm-5.3-flashx"])),
        ):
            client = TestClient(app.app)
            r = client.post("/api/settings", json={"api_key": "sk-new-987654321"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(config.DEEPSEEK_MODEL, "glm-5.3-flashx", "同供应商重存不该改模型")

    def test_public_deployment_only_lets_loopback_write(self):
        from starlette.requests import Request

        import app
        import config

        def req(host: str) -> Request:
            return Request({"type": "http", "client": (host, 1234), "headers": []})

        with mock.patch.object(config, "SHARE_TOKEN", "secret"):
            self.assertTrue(app._settings_writable(req("127.0.0.1")))
            self.assertFalse(app._settings_writable(req("203.0.113.9")))
        with mock.patch.object(config, "SHARE_TOKEN", ""):
            self.assertTrue(app._settings_writable(req("203.0.113.9")))


class MergedFlows(unittest.TestCase):
    """从旧链路合并进主链路的两个能力：先选方向、跑完追问。"""

    def test_directions_fallback_returns_three(self):
        import planner

        dirs = asyncio.run(planner.directions("rag 切分策略", mock=True))
        self.assertEqual(len(dirs), 3)
        self.assertTrue(all(isinstance(d, str) and d for d in dirs))

    def test_ask_context_only_uses_this_run(self):
        """追问材料必须只含本轮的表与结论：越界的答案就是编造。"""
        import app
        from schema import Claim, Evidence, EvidenceLevel, Metric, RunResult, TableRow

        def claim(cid: str, text: str, level: EvidenceLevel) -> Claim:
            return Claim(claim_id=cid, paper_id="p1", text=text, section="Results",
                         evidence=Evidence(evid_id=cid + "-e", paper_id="p1", claim_id=cid,
                                           quote="q", level=level))

        result = RunResult(
            run_id="r1", topic="测试主题", mock=True,
            table=[
                TableRow(paper_id="p1", title="Paper One", year=2024, method="AS-Cut",
                         dataset="NQ", metrics=[Metric(name="EM", value="46.2")],
                         worst_level=EvidenceLevel.A, used_in_conclusion=True),
                TableRow(paper_id="p2", title="Paper Two", year=2023, method="",
                         worst_level=EvidenceLevel.C, used_in_conclusion=False),
            ],
            claims=[claim("c1", "可核对的结论", EvidenceLevel.A),
                    claim("c2", "没核到的结论", EvidenceLevel.C)],
        )
        ctx = app.ask_context(result)
        self.assertIn("Paper One", ctx)
        self.assertIn("EM=46.2", ctx)
        self.assertIn("可核对的结论", ctx)
        # 弱证据要单独归到"不能当证据"那一节，而不是混在已核对结论里
        self.assertIn("未核对的结论", ctx)
        self.assertLess(ctx.index("已核对结论"), ctx.index("未核对的结论"))
        self.assertIn("因证据不足未进入结论", ctx)


if __name__ == "__main__":
    unittest.main(verbosity=2)
