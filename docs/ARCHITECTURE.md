# 架构与数据流

核对日期：2026-12-04。实现基线为 `453d5f1`；本次公开材料只补文档，不改变执行逻辑。

## 系统结构

```mermaid
flowchart TB
  UI["浏览器：四个功能界面与会话"] --> API["FastAPI：参数校验与任务接口"]
  API --> EX["Executor：每轮 State 与异步编排"]
  EX --> PLAN["Planner：查询、主题地图、方向确认"]
  PLAN --> SEARCH["多来源检索、去重、相关性筛选"]
  SEARCH --> READ["下载 PDF、解析分页文本"]
  READ --> EXT["模型字段抽取与有限定向补抽"]
  EXT --> VERIFY["引句定位、数值归属与比较条件检查"]
  VERIFY --> TABLE["对齐成表"]
  TABLE --> CRITIC["规则 Critic：检查缺口"]
  CRITIC -->|有限恢复| READ
  CRITIC --> SYNTH["有据归纳、阅读解释与待验证问题"]
  SYNTH --> RESULT["RunResult 与本轮完成进度"]
  RESULT --> UI
  EX --> TRACE["Trace JSONL 与 SSE"]
  TRACE --> UI
  EX --> MEMORY["文件记忆：论文要点"]
  MEMORY -->|历史背景| SYNTH
  EX --> STORE["本地结果、PDF 与文本缓存"]
```

图中的模块不是多个独立协商的智能体。当前实现是工作流式 Agent：主流程预设，
结合工具返回、证据缺口、有限恢复规则及用户确认调整后续动作。
没有任意任务图规划、独立多 Agent 仲裁或开放式自主研究能力。

## 五阶段与内部节点

| 用户看到的阶段 | 内部工作 | 关键实现 |
|---|---|---|
| 检索 | 计划、查询、主题地图、方向确认、多源召回和筛选 | [planner.py](../planner.py)、[exploration.py](../exploration.py)、[search_papers.py](../tools/search_papers.py) |
| 解析 | 下载、缓存验证、分页文本和章节 | [fetch_pdf.py](../tools/fetch_pdf.py)、[parse_sections.py](../tools/parse_sections.py) |
| 抽取 | 方法、数据集、数值、逐字引句和定向补抽 | [extract_claims.py](../tools/extract_claims.py) |
| 核对 | 连续引句匹配、独立单元格定位、结果归属与比较条件 | [verify_citation.py](../tools/verify_citation.py)、[cell_evidence.py](../tools/cell_evidence.py)、[comparisons.py](../tools/comparisons.py) |
| 成表 | 对齐、背景材料分离、综合归纳和阅读建议 | [build_table.py](../tools/build_table.py)、[synth.py](../synth.py)、[student_guide.py](../student_guide.py) |

内部会先建表、复核后重建表，再综合归纳；前端五阶段是阅读导航，不表示严格互斥执行。
不同来源和论文可以并行，阶段耗时不能相加作为整轮经过时间。
内部计划对象还保留 S1—S6 的细分步骤，它们不是六个独立 Agent。

## 状态和记忆

- 短期状态：`executor.State` 保存本轮候选、页文本、章节、字段、结论、完成进度、失败和重试等。
- 长期记忆：[memory.py](../memory.py) 将论文要点写成 JSON，按关键词重叠召回；没有向量数据库。
- 历史背景：综合归纳将历史与当前材料分开。记忆中可能含未完全核验的字段，不能称为已确认事实库。
- 文件版本：PDF SHA-256 标识当前证据所对应文件；摘要本身不证明引句、数值或解释正确。
- 会话：浏览器保存会话和选择；服务端以运行标识持久保存结果与事件。内存任务并非持久任务队列。

## 恢复路径

```mermaid
flowchart TD
  OBS["观察工具返回与字段状态"] --> SRC{"仅部分来源失败？"}
  SRC -->|已有候选| KEEP["保留其他来源材料并提示覆盖缺口"]
  OBS --> PDF{"全文或抽取失败？"}
  PDF -->|可恢复| RETRY["规则限定的重取、补抽或补处理"]
  PDF -->|仍失败| MARK["保留摘要线索或缺失标记"]
  OBS --> QUOTA{"明确模型额度错误？"}
  QUOTA --> STOP["停止同轮调用；同批评测不启动排队任务"]
  STOP --> SAVE["等待工作退出并保存已有成果"]
  OBS --> CANCEL["取消或评测超时"]
  CANCEL --> SAVE
  SAVE --> PARTIAL["部分结果，保留失败状态"]
```

下载失败不自动意味着重新规划研究题目。扩大年份或主题需要用户确认，
扩展主题中的背景材料不能替代原题证据。补处理复用已完成论文及其版本，
不等于任意独立新任务之间按模型、提示词版本共享完整抽取缓存。

运行模式不设整轮或阶段预算，保留单次请求超时；演示模式默认 225 秒，界面允许调整。
运行模式的方向确认一直等待用户；演示模式有 30 秒倒计时。
取消保存不涵盖断电、强制杀进程或所有后台线程的立即终止。

## 证据边界

A/B 级表示引句在原文定位；它们不能用于自动仲裁相互矛盾的科学结论。
每个字段和数值需独立检查。相同指标名也不等于实验设置可比。
源码与验证入口见[故障矩阵](FAILURE_MATRIX.md)和[评测方法](EVAL.md)。
