# 部署、配置与运行材料

## 已验证环境与复现范围

2026-12-04 使用现有 Windows 环境、Python 3.13.15 验证本地启动、离线合成流程和回归。
代码使用 `asyncio.TaskGroup` 等接口，需要 Python 3.11 或更新版本。
普通运行无需 Node；前端测试使用 Node.js 24.21.0。

| 组件 | requirements.txt | 现有验证环境 |
|---|---|---|
| FastAPI | 0.165.0 | 0.165.0 |
| Uvicorn | 0.54.0 | 0.55.0 |
| HTTPX | 0.28.1 | 0.29.0 |
| pypdf | 7.1.1 | 7.2.0 |
| Pydantic | 2.14.4 | 2.14.4 |
| jieba | 0.42.1 | 未安装，使用回退分词 |
| OCR 可选项 | rapidocr-onnxruntime、pypdfium2 | 未安装 |

原依赖清单保留不变；本次没有创建全新环境重新安装全部依赖，也未验证 Docker 镜像构建。
不能把现有环境的回归结果称为跨平台安装验证。大语言模型通过用户配置的远端接口运行，
不需要本机加载模型权重，也没有本机 GPU 推理性能数据。

## 本地启动

从源码根目录打开 Windows PowerShell：

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
$env:LITPILOT_HOST = '127.0.0.1'
$env:LITPILOT_PORT = '8004'
.\.venv\Scripts\python.exe scripts/run_dev.py
```

已有 `.env` 时不要覆盖；不要复制其他电脑的 `.venv`。
`start.bat` 会尝试创建环境、安装依赖并以 8004 启动；其安装失败路径还会尝试非固定版本依赖。
现场应提前确认环境可用，不把临时升级依赖当作演示步骤。

| 启动方式 | 端口 |
|---|---|
| Windows `start.bat` | 8004 |
| `python scripts/run_dev.py` | 默认 8000，可用 `LITPILOT_PORT` 更改 |
| Dockerfile | 默认容器端口 7860，由 `PORT` 控制 |

浏览器访问实际端口的 `/app?mode=review`。检查服务是否存活可读取 `/api/health`；
该接口不是文献库网络、模型余额和磁盘资源均正常的保证。

## 两类模式分别选择

- **离线语料**决定数据来源：开启后使用五篇合成示例，关闭后使用真实来源和上传材料。
- **演示/运行模式**决定处理预算及演示故障逻辑，不等于数据是否真实。

新会话前端默认 `mock=false`。即使服务端在无 key 时有默认 mock 推导，
也不能假定新会话自动改成离线；需要在设置中明确打开离线语料。
运行模式的方向确认一直等待用户，演示模式保留 30 秒倒计时；等待不计入处理时间。

运行模式无整轮/阶段处理预算，仍有单次工具超时。
演示预算默认 225 秒，设置界面支持 30—3600 秒；`.env` 中的默认预算值自身被限制为最多 225 秒，
它与请求中的自定义预算不是同一层。已经启动的任务不会因切换设置而重设预算。

## 常用配置

变量由 [config.py](../config.py) 读取，端口由 [run_dev.py](../scripts/run_dev.py) 读取。
手工修改 `.env` 需要重启；模型设置页面保存会热更新相应模型配置。

| 变量 | 默认或含义 |
|---|---|
| `DEEPSEEK_API_KEY` | 用户自己配置，勿公开真实值 |
| `DEEPSEEK_BASE_URL`、`DEEPSEEK_MODEL` | 默认 DeepSeek 地址与 `deepseek-chat`；可在界面更改 |
| `DEEPSEEK_BACKUP_BASE_URL`、`DEEPSEEK_BACKUP_API_KEY`、`DEEPSEEK_BACKUP_MODEL` | 可选备用；明确额度错误不继续切换备用重试 |
| `LITPILOT_CONNECTIONS`、`LITPILOT_MODELS` | 已保存的模型配置与列表，含连接密钥的配置应只放本机 |
| `LITPILOT_HOST`、`LITPILOT_PORT` | 本机绑定与端口，脚本默认 `127.0.0.1:8000` |
| `LITPILOT_DATA` | 结果、缓存、上传等数据根目录，默认项目 `data` |
| `LITPILOT_MOCK` | API 默认离线选择；前端显式选择可能覆盖它 |
| `LITPILOT_PAPER_LIMIT`、`LITPILOT_RECENT_YEARS` | 默认 5 篇、近 5 年，页面每轮选项可覆盖 |
| `LITPILOT_READ_CONCURRENCY` | 默认 2，限定 1—4 篇并行精读 |
| `LITPILOT_LLM_TIMEOUT`、`LITPILOT_HTTP_TIMEOUT` | 默认 90、30 秒 |
| `LITPILOT_FETCH_TIMEOUT`、`LITPILOT_PARSE_TIMEOUT` | 默认 25、90 秒；下载还受流式传输及服务行为影响 |
| `LITPILOT_SEARCH_TIMEOUT` | 综述侧单项检索默认 20 秒，包含内部等待与重试 |
| `LITPILOT_FIND_SOURCE_TIMEOUT`、`LITPILOT_FIND_LLM_TIMEOUT`、`LITPILOT_FIND_EXTRA_TIMEOUT` | 找论文默认 12、6、4 秒 |
| `LITPILOT_EXTRACT_CHARS` | 默认正文字符预算 14000，不是 token 数，也不是全文全量输入 |
| `LITPILOT_EXTRACTION_TIMEOUT`、`LITPILOT_SUPPLEMENT_TIMEOUT` | 默认 45、15 秒；部分演示预算可放宽相应等待 |
| `LITPILOT_FULLTEXT_LOOKUP_TIMEOUT`、`LITPILOT_MAX_EXTRACT_RETRY` | 开放全文定位默认 4 秒；重试数量还受执行器分支限制 |
| `LITPILOT_REVIEW_TIME_BUDGET` | 演示默认预算，运行模式不采用它作为整轮上限 |
| `LITPILOT_SHARE_TOKEN` | 对外访问口令；不是完整多租户权限系统 |
| `LITPILOT_RUN_BUDGET`、`LITPILOT_MAX_CONCURRENT` | 默认每日 40 轮、最多同时 3 个任务，与处理秒数、模型额度分别限制 |
| `LITPILOT_DIAG_UPLOAD_URL` | 默认空，仅在配置后使用诊断上传服务 |

## 可选容器入口

仓库已有 [Dockerfile](../Dockerfile)，基于 Python 3.12，以下为未在本次重新构建验证的入口示例：

```sh
docker build -t litpilot-local .
docker run --rm -p 127.0.0.1:7860:7860 --env-file .env -v litpilot-data:/app/data litpilot-local
```

不要把 `.env` 或私人数据加入镜像。项目没有在本次新增 Compose 文件或声称一条命令已经跨环境验证。

## 数据目录与诊断

| 位置 | 内容 |
|---|---|
| `data/runs` | 结果 JSON、事件 JSONL，可能含引句及研究主题 |
| `data/cache` | 来源元数据、PDF、解析文本 |
| `data/memory` | 跨轮论文要点，默认排除离线记录的真实历史召回 |
| `data/uploads` | 用户上传，不能随源码公开 |
| `data/reviews`、`data/annotations` | 本机批注和人工标注材料 |
| `data/diagnostics`、`logs` | 诊断包与服务日志，可能含原文片段 |

诊断入口可导出本地现场；一般异常可能自动生成诊断包，额度不足走明确停止分支。
默认没有上传地址，配置上传服务后才会发生外部发送。诊断包不含 `.env` 不等于完全不含敏感原文，
分享前仍需检查。公开 Git 文档与私有提交材料采用白名单区分。

从专用检查终端运行[回归命令](EVAL.md#本地回归命令)。停止服务或应用后端更新前，确认没有运行任务。
前端资源更新通常刷新即可；后端模块已加载的旧进程需要重启。
