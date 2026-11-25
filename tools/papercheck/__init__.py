"""论文核对三件套（vendored）。

来源：`C:\\Users\\lkj15\\WorkBuddy\\2026-11-23-19-08-57\\paper-source-verifier\\scripts`
（author: 本人的 workbuddy skill「paper-source-verifier」，2026-11-23 复制）。

原样复制、未改逻辑，理由有两条：
1. 它们只用标准库，直接 import 比再实现一遍单位换算/DOI 解析可靠；
2. skill 的纪律写在原文件里，改一份就分叉了。

三个模块各管一件事：
- `extract_claims.extract(text)`：正则抽「带数字/带引用」的候选句（机器初筛，人工复核是 skill 的硬要求）；
- `verify_doi.verify_one(doi)`：doi.org + Crossref + DataCite 三路核验 DOI 与元数据；
- `compare_numbers.compare_one(claimed, source)`：单位归一后的数值比对。

许可：这三个文件是项目作者自己的 skill 脚本，随本项目一并分发（未引用任何第三方代码，
运行时只用标准库），因此不引入额外的许可证义务；上游 skill 若另有声明，以其为准。
"""
