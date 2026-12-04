# 评测方法与口径

## 当前证据分层

| 证据 | 范围 | 可以说明什么 |
|---|---|---|
| Python 回归 | 2026-12-04 隔离源码包，361 项通过 | 已编码契约、取消、恢复、证据与接口用例通过 |
| 前端回归 | 同日提示更新后，62 项通过 | 会话归属、计时、分批结果、恢复提示及 DOM 契约 |
| 页面检查 | `scripts/check_frontend.py` | 页面归属、ID 和样式引用一致性，不代替浏览器 |
| 离线冒烟 | 5 篇合成示例，5 份抽取、16 条结论、15 条定位 | 本机 API 主流程可用，不代表在线准确率 |
| 历史配对评测 | 2026-12-01，20 条真实主题，v2 | 当时模型、网络、缓存和版本条件下的输出与耗时 |
| 独立人工复核 | 尚未完成 | 不报告语义正确率或学生学习收益 |

本次公开文档整理不会生成新的真实联网成绩。具体故障对应测试见[矩阵](FAILURE_MATRIX.md)。

## 本地回归命令

在专用 PowerShell 终端，从项目根目录运行，不改变现有演示服务进程：

```powershell
$env:PYTHONUTF8 = '1'
$env:LITPILOT_DATA = Join-Path (Get-Location) '.local-check/data'
$env:DEEPSEEK_API_KEY = ''
$env:DEEPSEEK_BACKUP_API_KEY = ''
$env:LITPILOT_CONNECTIONS = '[]'
.\.venv\Scripts\python.exe -m unittest discover -s tests -p 'tests_*.py'
node --test tests/*.test.cjs
.\.venv\Scripts\python.exe scripts/check_frontend.py
```

测试采用 `tests_*.py` 的 unittest 发现规则，不需要临时切换到 pytest 或添加未验证的覆盖率门槛。
上述隔离数据目录是检查产物，不应提交缓存、原文或运行输出。

固定合成参考可分别执行：

```powershell
New-Item -ItemType Directory -Force evals/results | Out-Null
.\.venv\Scripts\python.exe tools/run_evidence_eval.py
.\.venv\Scripts\python.exe tools/run_origin_eval.py --output .local-check/origin-reference.json
```

`run_evidence_eval.py` 使用 [evidence_reference.json](../evals/evidence_reference.json) 的 12 个合成位置标准答案；
它在当前本机验证中为 12/12。归属参考见 [origin_reference.json](../evals/origin_reference.json)，
属于回归/校准片段，不是独立人工标注的真实论文测试集。

## 主题任务与对照

输入主题清单为 [tasks.json](../evals/tasks.json)。离线执行示例：

```powershell
.\.venv\Scripts\python.exe tools/run_eval.py --limit 5 --mock --output .local-check/eval-mock
```

真实联网评测会访问数据库并消耗模型额度，不能为了补文档自动执行。已准备额度和材料许可时可执行：

```powershell
.\.venv\Scripts\python.exe tools/run_eval.py --limit 20 --controls --output .local-check/eval-online
```

保存逐任务结果、模型、源码摘要、超时和缓存条件。评测包装器默认每任务等待上限 900 秒，
它独立于网页的运行/演示模式。达到评测上限后读取执行器保存的部分成果，
论文数和结论数不应被无条件记成零；中断仍不算成功完成。

当前 `no_critic` 是同次首轮结果的配对快照。需要实际完成其归纳时，
[finalize_eval.py](../tools/finalize_eval.py) 的 `--complete-synthesis` 会产生额外模型调用。
`single_prompt` 使用相同论文及首轮文本预算进行一次结构化批量问答，不代表所有聊天产品。
各组用同一引句核验器评分，不能一组取消核验器、另一组保留后直接比较。

## 历史二十任务结果

来源：[历史报告](../evals/results/v2-20261201-public/report.md)、[来源条件记录](../evals/results/v2-20261201-public/provenance.json)。
这是旧版 v2、真实网络与已有缓存混合的结果，不是 `453d5f1` 的在线重测。

| 流程 | 任务数 | 流程完成率 | 有定位结论的任务 | 引句定位率 | 平均秒 | P95 秒 |
|---|---:|---:|---:|---:|---:|---:|
| 完整流程 | 20 | 100.0% | 19/20 | 315/476，66.2% | 216.0 | 382.1 |
| 无 Critic 对照 | 20 | 100.0% | 18/20 | 211/476，44.3% | 153.2 | 298.8 |
| 单次结构化提示 | 20 | 90.0% | 17/20 | 119/176，67.6% | 27.8 | 44.9 |

完整流程通常输出更多结论。按预先约定、每篇只取输出顺序前两条时，完整流程定位率为 64.9%，
单次提示为 67.6%。不能据此宣称完整流程普遍更准确，也不能忽略成本和任务覆盖差异。
无 Critic 对照共享检索、下载和首轮抽取前缀，并非重新独立重复所有步骤。

## 当前 v3 指标

[evaluation.py](../evaluation.py) 的 `VERSION = 3`，将以下维度分开：

- 引句定位率：可定位 A/B 结论除以全部结论。不是中文解释或学术结论的正确率。
- 字段存在：方法、数据集和数值是否抽出；有数值但归属待确认不等于没有抽出。
- 字段定位：独立字段证据是否定位；整篇证据等级不能替代单元格定位。
- 实验就绪：原创归属和比较条件是否满足当前规则；仍需人工复核。
- 流程完成、候选召回、可用结果和部分成果分别记录，不能统称为“成功”。

失败任务留在总体分母。实验字段分母排除综述/理论材料，失败或类型未知的候选不能消失；
全部为背景材料时实验字段指标不适用。旧报告保留旧口径，不能直接与 v3 的百分比比较。
只有两位独立复核者完成抽样标注并处理分歧后，才报告已标注子集的人工正确率。

## 耗时、成本和限制

界面处理时钟排除方向等待；服务端指标还记录演示节奏停顿。
评测脚本的 `seconds`、界面经过时间和 `metrics.duration_s` 有不同计时入口，应标明字段。
并行阶段的时间可能重叠，不应求和作为总耗时。

缓存命中、模型、服务端排队和上下文会影响结果。代码里的价格表不是供应商账单；
没有当前全任务成本最优曲线，不声称预热使每轮快一个数量级或二次成本为零。
没有在这次文档更新中新增跨平台、真实网络混沌或独立人工语义评测。
