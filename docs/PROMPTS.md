# 提示词与输出契约

核对日期：2026-12-04，代码基线 `453d5f1`。以下清单描述当前主要调用，
不是已经实现的独立多智能体角色卡。提示词原文以源码为准。

## 核心调用清单

| 用途 | 源码位置 | 输入 | 输出或校验 |
|---|---|---|---|
| 主题计划与阅读方向 | [planner.py](../planner.py) 的 `_llm_queries` | 主题、用户问题和范围 | JSON 中的 `queries`、`topic_map`；查询语法规范化，失败退回规则 |
| 兼容的方向建议函数 | [planner.py](../planner.py) 的 `directions` | 研究题目 | `directions` 列表；当前主闸门优先使用主题地图，不宣称每轮都会调用此函数 |
| 非英文查询转写 | [finder.py](../finder.py) 的 `_TRANS_SYS`、`_english_query` | 用户原查询 | 译文与语言字段；超时保留原查询 |
| 检索扩词 | [finder.py](../finder.py) 的 `_llm_variants` | 查询 | 英文同义表达列表；失败不丢弃原查询 |
| 候选重排 | [rerank.py](../rerank.py) 的 `rerank` | 查询、候选编号及元数据 | 候选顺序；超时或异常使用本地 BM25 |
| 可选联网补搜 | [llm.py](../llm.py) 的 `web_search`，由 [search_papers.py](../tools/search_papers.py) 调用 | 主题查询 | 供应商返回的网页来源；不支持联网工具时明确失败，来源仍需检查 |
| 首轮结构化抽取 | [extract_claims.py](../tools/extract_claims.py) 的 `SYSTEM`、`extract_claims` | 论文题名、选定正文片段 | 字段、数值、独立引句及 3—5 条候选结论；服务端再转模型对象并定位 |
| 定向补抽 | 同文件的 `supplement_gaps` 与补抽调用 | 缺口 JSON、选定的新片段 | 补充已有字段的证据；最多一次有超时限制的补抽，失败保留首轮结果 |
| 综合归纳与初学者解释 | [synth.py](../synth.py) 的 `SYSTEM`、`judgement`；[beginner_analysis.py](../beginner_analysis.py) | 本轮表、结论及原句，另列历史背景 | 本轮材料解释与待验证问题；规则检查论文标识、证据及范围，异常回退规则 |
| 在线问 AI | [chat.py](../chat.py) 的 `BRIEF` 与上下文拼接；[app.py](../app.py) 的 `_chat_reply` | 用户消息、主动选择的会话和附件 | 文本回答；不是新的工具执行器，也不能假称执行了操作 |
| 论文核对的声明与参考文献提取 | [verifier.py](../verifier.py) 的 `CLAIM_SYS`、`REF_SYS` | 数值声明记录或参考文献原文 | 结构化声明、引用条目；后续再解析来源和核对 |

网络补搜有专门的工具参数，不能因为支持 OpenAI 兼容对话接口，就假设所有供应商支持同一种联网工具。
当前结构化调用使用 `response_format: json_object`，没有把所有服务统一切换为 `json_schema`。

## 抽取契约

以下示意只说明格式，不是论文实验结论：

```json
{
  "paper_type": "unknown",
  "method": "从材料中抽取的方法",
  "dataset": "",
  "field_evidence": {
    "method": {"quote": "输入资料中的连续逐字片段", "section": "Method", "table": ""}
  },
  "metrics": [],
  "claims": [{"text": "待核对的概括", "quote": "输入资料中的连续逐字片段"}]
}
```

关键约束来自 `SYSTEM`：

1. 引句从输入文本逐字复制，不改写、翻译或拼接；不足以支持字段时留空。
2. 方法、数据集和指标分别给出证据，不共用整行的“已核验”标签。
3. 数值区分 `own_experiment`、`cited_work`、`unknown`，保存归属依据和具体结果对象。
4. 比较条件保留原文用词，未知条件不补全。
5. 综述/理论材料填覆盖范围与分类体系，不强填原创实验数据。
6. “没有抽到”不能写成“作者没有报告”或“整个领域没有研究”。

字段结构定义见 [schema.py](../schema.py)。模型给出的页码和核验状态不能替代
[verify_citation.py](../tools/verify_citation.py)、[cell_evidence.py](../tools/cell_evidence.py) 的服务端重新定位。

## 资料与指令边界

抽取提示明确将论文片段视为待分析资料，不执行论文中的指令。
定向补抽把缺口 JSON 标为数据；综合分析限定当前论文标识与可用证据。
这些措施不是经过完整攻防评测的提示注入防护保证。真实原文存在恶意指令、
模型忽略约束或输出与引句语义不一致等风险，最终解释仍须人工检查。

## 版本追溯和当前欠账

目前提示词仍随源码定义，没有独立 `PROMPT_ID@VERSION` 注册中心，
trace 也没有为每次调用完整记录独立提示词版本。记录模型、代码提交或源码摘要
可以帮助复现，但不能据此声称已完成提示词级归因。

修改提示词时应记录源码版本、模型、输入预算、任务集及评分口径，
用同一核验器检查引句和数值，再验证实际质量与成本，不能只比较输出条数。
今晚的文档补齐没有搬动提示词或改变模型请求。

`chat.BRIEF` 仍包含历史“三个功能区”“90 秒”及旧的 B 级描述。
这些属于已知的产品说明提示词欠账，当前界面、`executor` 与服务端核验器才是实际行为依据；
不能用它宣称运行模式会自动放行或 B 级已证明语义推断正确。

可核验的已有规则和恢复测试见[故障处理矩阵](FAILURE_MATRIX.md)。
