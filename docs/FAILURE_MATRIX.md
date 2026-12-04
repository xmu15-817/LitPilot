# 故障处理矩阵

核对日期：2026-12-04，业务代码基线 `453d5f1`。
这是一份已有行为与测试索引，不是新做的真实网络混沌评测，也不声称“任意故障均能成功完成”。

## 后端已有断言

表中的 `类名.方法名` 可以按后面的 unittest 命令直接执行。

| 编号与情形 | 当前处理与可见结果 | 实际测试位置与入口 |
|---|---|---|
| F01 单个检索来源很慢 | 停止等待慢源，保留快源候选；来源失败仍记录 | [tests_find_latency.py](../tests/tests_find_latency.py)：`SearchLatency.test_slow_source_is_cancelled_and_fast_results_survive` |
| F02 文献库 403/429 | 不对访问限制或限流立即做无效重试；不等同模型余额不足 | [tests_review_regressions.py](../tests/tests_review_regressions.py)：`ReviewSearch.test_permission_denied_and_rate_limit_are_not_immediately_retried` |
| F03 查询翻译超时 | 保留原查询继续检索，而不是空白失败 | [tests_find_latency.py](../tests/tests_find_latency.py)：`SearchLatency.test_translation_timeout_falls_back_to_original_query` |
| F04 模型重排超时 | 使用本地 BM25 排序，候选不因模型排序失败消失 | [tests_find_latency.py](../tests/tests_find_latency.py)：`SearchLatency.test_rerank_timeout_returns_bm25_order` |
| F05 PDF 解析等待超时 | 返回可见 ToolError，执行器可保留摘要线索；不保证底层解析线程立即终止 | [tests_core.py](../tests/tests_core.py)：`ParseTimeout.test_hung_parser_raises_tool_error` |
| F06 引句跨长段拼接、改数字或否定词 | 不以累计相似字符给 A/B，保留真实命中与不确定性 | [tests_learning_review.py](../tests/tests_learning_review.py)：`ContinuousQuotes.test_distant_fragments_cannot_be_a_or_b`、`ContinuousQuotes.test_fuzzy_cannot_change_number_or_negation` |
| F07 定向补抽失败 | 保存首轮字段，不因补抽失败丢弃已有结果 | [tests_extraction_quality.py](../tests/tests_extraction_quality.py)：`TargetedExtraction.test_supplement_failure_preserves_initial_fields` |
| F08 模型 HTTP 402 | 单次错误立即停止重试，不继续切备用源；给出额度处理提示 | [tests_interruption_recovery.py](../tests/tests_interruption_recovery.py)：`QuotaFailures.test_json_402_does_not_retry_sleep_or_failover` |
| F09 同批评测额度耗尽 | 取消同批活动任务并保存各自成果，排队任务标记跳过，保留失败分母 | [tests_interruption_recovery.py](../tests/tests_interruption_recovery.py)：`PartialRecovery.test_batch_quota_cancels_other_active_runs_and_preserves_each_snapshot` |
| F10 评测包装器超时 | 读取实际部分成果，保存论文和结论计数；不算完整成功，不继续对照调用 | [tests_interruption_recovery.py](../tests/tests_interruption_recovery.py)：`PartialRecovery.test_eval_timeout_keeps_counts_without_passing_completion_or_controls` |
| F11 取消并发精读 | 等待活动 worker 退出，不再启动队列中的论文；与全局进程强杀区分 | [tests_reading_performance.py](../tests/tests_reading_performance.py)：`ReadingWorkers.test_cancel_joins_workers_and_does_not_start_queued_papers` |
| F12 运行模式长时间等方向 | 等待用户明确确认，不套用演示倒计时 | [tests_hitl.py](../tests/tests_hitl.py)：`ExecutorGateTest.test_run_mode_waits_for_manual_confirmation_past_demo_timeout` |
| F13 演示处理预算耗尽 | 标记预算触顶，取消并等待当前工作退出，保留已完成字段 | [tests_execution_budget.py](../tests/tests_execution_budget.py)：`ExecutionBudget.test_partial_result_is_saved_with_completed_fields` |
| F14 运行模式残留旧预算 | 忽略保存的演示预算，仍保留单次工具错误；不因旧设置截断整阶段 | [tests_execution_budget.py](../tests/tests_execution_budget.py)：`ExecutionBudget.test_run_mode_ignores_saved_and_default_budgets_and_finishes_all_papers` |
| F15 部分结果的状态恢复 | API 返回已中断与结果可读标记，前端可加载材料，不冒充全部完成 | [tests_interruption_recovery.py](../tests/tests_interruption_recovery.py)：`PartialRecovery.test_api_exposes_partial_result_as_interrupted_with_result_available` |

F01—F15 是 15 类行为，不等于只有 15 个测试，也不代表覆盖所有组合。
其中慢源、模型响应和取消使用替身或合成片段，不能推导真实数据库成功率。

## 前端已有断言

| 情形 | 当前处理 | 已有测试 |
|---|---|---|
| 确认请求 503 或断网 | 方向面板与输入保留，可再次提交 | [frontend_review_requests.test.cjs](../tests/frontend_review_requests.test.cjs) 的 `failed query confirmation retains the direction panel and input after ...` |
| 连续点击相同检索 | 复用一次创建请求与订阅，避免重复开始 | [frontend_streaming.test.cjs](../tests/frontend_streaming.test.cjs) 的 `continuous clicks share one start request and one subscription` |
| 丢失最终 SSE 事件 | 重连读取任务状态，已完成则加载结果 | 同文件的 `a finished review is loaded after reconnect even when the final SSE event was missed` |
| 中断但已有成果 | 加载保存结果，显示“已中断、已保留部分结果” | 同文件的 `an interrupted review with a saved result loads the material and labels it partial` |
| 部分来源失败 | 已有论文使用黄色提醒，下载/抽取数量分开；无论文仍是错误 | [frontend_recovery_notice.test.cjs](../tests/frontend_recovery_notice.test.cjs) |
| 历史记录缺少完成状态 | 只显示已有抽取记录，不猜测已完成数量 | 同文件的 `legacy fields are reported as records without inventing a completion state` |

## 定位实现

- 来源与筛选：[finder.py](../finder.py)、[search_papers.py](../tools/search_papers.py)、[search_jobs.py](../search_jobs.py)。
- 错误类型与额度停止：[tools/base.py](../tools/base.py)、[llm.py](../llm.py)。
- 并发、预算与保存：[executor.py](../executor.py) 的 `_read_papers`、`_budget_call`、`execute`、`_save_partial`。
- 引句与独立字段：[verify_citation.py](../tools/verify_citation.py)、[cell_evidence.py](../tools/cell_evidence.py)。
- 评测失败分母：[evaluation.py](../evaluation.py)、[run_eval.py](../tools/run_eval.py)。
- 状态与提示：[app.py](../app.py)、[web/app.js](../web/app.js)、[web/recovery.js](../web/recovery.js)。

## 验证入口与未覆盖范围

在[隔离检查终端](EVAL.md#本地回归命令)设置数据目录和空密钥后，可单独运行一个测试：

```powershell
.\.venv\Scripts\python.exe -m unittest tests.tests_interruption_recovery.PartialRecovery.test_eval_timeout_keeps_counts_without_passing_completion_or_controls
node --test tests/frontend_streaming.test.cjs tests/frontend_review_requests.test.cjs tests/frontend_recovery_notice.test.cjs
```

已有全量记录为 361 项 Python 和 62 项前端测试通过；本次文档更新已核对并执行表中 16 个后端恢复测试，全部通过。
同时执行上述三个前端测试文件的 21 个用例，全部通过；文档链接和公开白名单另行检查。
完整命令和历史成绩见[评测方法](EVAL.md)，不能把自动化替身测试改称真实网络“15/15 混沌成功”。

下列能力没有因此获得验证保证：强杀进程/断电恢复、供应商已接受请求的撤销或幂等计费、
扫描件全链路、任意复杂表格行列还原、真正的语义蕴含判断、全部数据库同时不可用时仍能完成，
以及跨进程、多机和多租户负载下的恢复。发现这些情况应明确保留失败与范围限制。
