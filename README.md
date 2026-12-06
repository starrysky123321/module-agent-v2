# Module Agent — 科研论文发现与 ReAct 自主复现 Agent 平台

**Module Agent** 是一套面向科研人员的多用户 AI 科研助手，融合 **账号引导与长短期记忆**、**arXiv / OpenAlex 主动个性化科研日报**、**官方代码证据归因** 与 **ReAct（Thought → Action → Observation）Docker 隔离沙箱自主复现**，同时提供零中间件 `stdio` **MCP 服务**供 IDE 直接调用。

## 系统架构与核心闭环

```mermaid
flowchart LR
    U["用户浏览器<br/>/login · /"] --> AUTH["Auth & Onboarding<br/>scrypt + HS256 JWT"]
    AUTH --> UI["统一三栏工作台<br/>今日科研日报 · 论文检索 · 复现工作台"]
    UI -->|"手动生成 / digest-worker 定时"| DIG["个性化科研日报<br/>arXiv + OpenAlex · 每方向篇数 · 源码筛选"]
    UI -->|"搜索 / 选文 / 忽略反馈（幂等去重）"| MEM["长短期记忆<br/>WorkingMemory · UserResearchProfile · EpisodicMemory"]
    DIG <--> MEM
    UI -->|"选定论文（自动克隆 GitHub / 无仓库从零建工作区）"| REACT["ReAct 自主复现引擎<br/>8 大工具 · 取消任务 · 清理工作区"]
    REACT <--> MEM
    REACT --> DOCK["Docker 断网只读沙箱<br/>tests/ 只读挂载防作弊 · 资源配额"]
    UI -.->|"经典分布式编排 & 独立 MCP"| WF["PG Outbox/Inbox + RabbitMQ 仲裁队列<br/>官方代码证据归因 · stdio MCP Server"]
```

### 核心能力一览

- **账号认证与首次引导**（`/login`、`/api/v1/auth/*`）：加盐 `scrypt` 密码哈希 + HS256 JWT，新用户注册后一步勾选研究方向（可跳过），偏好数据持久化于 `agent_users.research_profile` JSONB。
- **短期与长期记忆**（`src/module_agent/memory/`）：
  - **短期工作记忆（`WorkingMemory`）**：滑动窗口 + Token 预算自动压缩 + 置顶事实（`pinned_facts`），避免长链路复现撑爆上下文；
  - **长期偏好记忆（`UserResearchProfile`）**：从搜索、选文与忽略行为中无感自动学习（以 `(user_id, event_key)` 幂等去重）；
  - **长期复现经验（`EpisodicMemoryEntry`）**：验证通过的修复方案自动沉淀，支持词法 + 向量余弦混合召回复用。
- **主动个性化科研日报**（`src/module_agent/digest/`、`digest-worker`）：联合召回 arXiv 与 OpenAlex 最新论文并自动抽取 GitHub 仓库链接；支持在居中**「日报设置」弹窗**里动态增删研究方向、配置**每个方向推荐篇数**（`digest_per_topic_k`）、屏蔽词与**仅看带源码论文**（`digest_require_code`），并由后台 `digest-worker` 定时推送。
- **统一 ReAct 自主复现与 Docker 安全沙箱**（`src/module_agent/react/`）：
  - 挂载 **8 大工具**（`list_dir`、`read_file`、`search_code`、`edit_file`、`write_file`、`run_in_sandbox`、`recall_memory`、`pin_fact`），内置防路径穿越、重复调用防死循环与环境故障短路；
  - **有仓库自动浅克隆，无仓库自动创建含 `PAPER_CONTEXT.md` 的空白工作区从零复现**；
  - **`DockerSandboxRunner`**：`--read-only`、`--network=none/bridge`、`--cap-drop=ALL`、`--security-opt=no-new-privileges`、CPU/内存/超时页面明面可调，并对 `tests/` 只读挂载防模型改断言作弊；支持每 2 秒轨迹实时轮询、**一键停止复现**（`POST /api/v1/react/traces/{trace_id}/cancel`）与**一键清理托管工作区**（`POST /api/v1/react/workspaces/cleanup`）。
- **异步可靠编排与独立 MCP 服务**：文献与代码任务双侧对称落地 **PostgreSQL Outbox/Inbox + RabbitMQ 仲裁队列** 与 `NullPool` 独立写连接 `Advisory Lock`；官方代码证据归因（PDF 声明 + 落地页 + GitHub 元数据 + 0.60 引用封顶）复用于零中间件 **`stdio` MCP Server**。

---

## 核心评测与压测数据

| 维度 | 评测/压测场景 | 实测结果 |
| --- | --- | --- |
| **沙箱复现修复** | 22 题真实 Docker 沙箱评测 | 通过率由 **18.2% 升至 90.9%**，环境故障 **0 无效调用** |
| **官方代码归因** | 16 组正样本 + 15 组高星第三方负样本 | 候选准确率 **100%**，负样本 **0 误归因**，在线 **P95 35.6 s → 19.4 s** |
| **状态机编排基准** | Mock 节点编排压测（vs LangGraph） | 吞吐 **641.5 runs/s**（提速 **14.95×**），内存下降 **76%** |
| **工作流恢复演练** | 真实 PG + RabbitMQ 20 并发与故障恢复 | 55 个工作流全部完成，20 并发档 **20/20 完成**，端到端 P95 **9.30 s**（[记录](docs/evidence/workflow-recovery.md)） |

---

## 底层多 Agent 编排与工作流详情

工作流引擎由纯 Python 状态机驱动（v2 已移除 LangGraph 依赖，见 [V1_VS_V2_ARCHITECTURE.md](V1_VS_V2_ARCHITECTURE.md)），状态保存在 PostgreSQL `module_workflow_states`（JSONB + advisory lock），即使 API 或 Worker 重启也可幂等续跑。

> 历史工作流验收录屏与证据：[DropEdge 录屏](docs/evidence/workbench-dropedge.webm) · [人工选文截图](docs/evidence/workbench-selection.png) · [仓库归因复现记录](docs/evidence/repository-matching.md)

## 四个 Agent 分别做什么

| Agent | 主要职责 |
|---|---|
| Literature Agent | 规划检索词，聚合论文来源，去重、筛选、排序并提取方法画像 |
| Code Agent | 从 GitHub、论文 PDF 和论文页面发现仓库，判断可信度并获取代码 |
| Validation Agent | 对仓库或复现产物进行静态检查，以及显式授权的隔离验证 |
| Supervisor Agent | 校验工作流状态，决定下一步、等待、重试或结束 |

Agent 之间不直接传递数据库对象或 HTTP 对象，而是通过 Pydantic 领域模型和
持久化工作流状态交换数据。这样每个 Agent 都可以独立测试和替换实现。

## 体验真实训练

当前提供一个已审核的 **M5 / MNIST 两轮试跑**，不是任意论文自动复现，也不是论文完整实验。

在已有服务启动并执行 `uv run alembic upgrade head` 后，在有 NVIDIA GPU、Docker NVIDIA
runtime 和 `curl` 的执行机上，另开终端运行（数据库连接指向同一套 PostgreSQL）：

```bash
uv run python -m module_agent.cli.run_experiment_worker
```

在网页点击“M5 / MNIST 试跑案例”，检索并选择对应论文。代码与静态验证流程结束后，
在“真实实验”面板选择执行机和预算，生成计划并逐项确认。只有确认后才下载固定源码、
MNIST 与依赖镜像，再在断网容器中训练和独立评估；首次准备镜像约需 16 GB 缓存空间，
不计入输出限额。CPU、内存和执行时间有限额，GPU 显存没有硬限额。

页面可查看阶段与日志、停止实验、下载指标和模型权重。结果持久化到当前任务的子实验，
不会把历史试跑结果套到其他论文。实验 Worker 使用 PostgreSQL 队列串行领取任务；
这个案例使用已审核的固定作者代码配方，并非自动发现链路的任意代码产物；
原流程的代码获取失败与试跑成功可以同时存在，页面分别记录，不代表通用代码复现已成功。
进程中断不自动重训，需检查执行机后重新生成计划。API 不需要挂载 Docker socket。
原仓库未发现源码许可证，运行前请自行确认使用权限；不要把生成的权重当作已验证的论文结论。

## 当前能力

### 文献检索

- 接入 OpenAlex 和 Semantic Scholar；
- 支持主题、关键词、排除词、时间范围和指定会议期刊；
- 支持 CCF、ICORE 等会议期刊等级筛选；
- 使用 DOI 和规范化标题进行跨来源去重；
- 可使用 Qwen 扩展英文检索词、评估相关性并提取方法画像；
- 单个来源失败时自动降级，保留其他来源的结果。

### 代码发现与复现

- 通过 GitHub 搜索、论文 PDF、论文页面和补充材料发现代码仓库；
- 根据论文直链、DOI、标题、作者和关键词生成可解释的可信度评分；
- 区分官方仓库、作者仓库、第三方实现以及证据不足的候选；
- 安全浅克隆仓库并固定 commit SHA；
- 分析依赖文件、入口、数据集、模型权重和可能的算法模块；
- 没有可信仓库时生成复现计划和明确标记的候选工程。

### 验证与工作流

- 原工作流默认只进行静态检查；ReAct 复现可调用执行工具；
- 可显式启用受 CPU、内存、网络和超时限制的 Docker 沙箱及冻结验收测试的有界自愈闭环；
- 在论文选择和异步任务处暂停，并从 PostgreSQL 持久化状态机幂等恢复；
- 提供零中间件轻量 MCP Server（`uv run python -m module_agent.cli.run_mcp_server`）供 IDE 编码 Agent 直接调用；
- 保存 LiteratureRun、CodeRun、ValidationRun 和总工作流生命周期；
- 支持超时、取消、有限重试和死信恢复；
- 提供 Prometheus 指标、Grafana 面板和 Alertmanager 告警。

## 个性化科研日报

在工作台注册时可以填写职业、学历、兴趣方向和当前科研方向。打开「今日科研日报 → 研究画像与日报偏好」后，可以编辑订阅方向，限定会议期刊、关闭预印本、要求附代码链接，或清空个性化记录。

日报从 arXiv 和 OpenAlex 按订阅方向召回论文并跨源去重，每个方向默认推荐 3 篇，可在设置中调整为 1–10 篇。启用个性化后，搜索、选文和反馈记录会影响后续排名。配置 Qwen 时，入选论文显示中文概括、相关的阅读建议和论文原文依据。模型或依据不可用时，页面显示摘要原文中描述方法和结果的片段。

Docker Compose 的 `digest-worker` 会在用户本地时间每天 08:00 后生成当天的日报，前提是用户已开启日报并订阅了研究方向。也可以在工作台点击「更新今日推荐」，或为指定用户通过 CLI 手动生成。

```bash
uv run python -m module_agent.cli.run_daily_digest USER_ID
```

## 技术架构

项目采用模块化单体：代码在同一仓库中，但每项业务能力都有独立的领域模型、应用层
和基础设施适配器。

```text
src/module_agent/
├── main.py                                  FastAPI 应用入口与路由装配
├── auth/                                    注册、登录、首次引导与用户画像
├── memory/                                  工作记忆、用户反馈与情景记忆
├── digest/                                  个性化论文召回、排序与日报
├── react/                                   ReAct 循环、工具、沙箱与复现轨迹
├── literature/                              文献检索、质量筛选与人工选文（DDD 分层）
│   ├── domain/                              Paper、SearchRequest、Selection、事件与端口契约
│   ├── application/                         LiteratureAgent、检索去重、选文确认/换选（selection.py）
│   ├── adapters/
│   │   ├── sources/                         OpenAlex、Semantic Scholar、Crossref 撤稿核验
│   │   ├── llm/                             Qwen 查询规划、相关性重排、方法画像抽取
│   │   ├── database/                        Paper/Run/Selection 仓储与 Outbox 事务表
│   │   └── messaging/                       RabbitMQ 队列、完成事件发布/消费与死信消费
│   ├── workers/                             search / outbox / completion / dead_letter Worker
│   └── api/                                 检索、任务启停、选文与同任务换选接口
├── code/                                    官方代码归因、克隆固定与降级复现
│   ├── domain/                              CodeArtifact、RepositoryCandidate、GitHub 链接解析
│   ├── application/
│   │   ├── discovery.py                     共享 4 步引擎（发现→评分→补证→弃选，Code/MCP 共用）
│   │   ├── scoring.py                       可解释证据权重打分、BibTeX 封顶与否定声明过滤
│   │   ├── harness.py                       BoundedRepositoryEvidenceHarness 有界证据补查
│   │   └── agent.py                         CodeAgent（拉仓固定 commit 或按需生成复现原型）
│   ├── adapters/                            PDF/落地页抓链、GitHub API、Git 克隆、工作区预算、Qwen 复现
│   ├── workers/                             code / completion / dead_letter Worker
│   └── api/                                 CodeRun 查询接口
├── validation/                              分级代码校验与受控沙箱执行
│   ├── domain/                              ValidationPolicy、SandboxValidationOptions、ValidationReport
│   ├── application/                         ValidationAgent、只读静态检查器、状态裁决与持久化运行
│   ├── adapters/                            Docker 只读断网限配额沙箱（docker.py）、文件/Git 扫描
│   └── api/                                 ValidationRun 查询接口
├── workflow/                                核心编排与状态持久化（v2 纯 Python 引擎）
│   ├── graph.py                             ModuleBuildWorkflow 纯 Python 异步状态机驱动器
│   ├── service.py                           启停、恢复、按需后置验证、同任务换选与结果读取
│   ├── coordinator.py                       文献/选文/工作流跨领域协调器
│   ├── state_store.py                       WorkflowStateStore 抽象与内存实现
│   ├── repair.py                            ValidationRepairLoop 有界修复闭环与环境故障分类
│   ├── result.py                            ModuleBuildResult 与独立交付结果（WorkflowDeliveryOutcome）
│   ├── report.py                            单文件可审阅 Markdown 验证报告生成器
│   ├── lifecycle_service.py                 超时、取消、断点续跑与换选重开生命周期管理
│   ├── adapters/database/                   PG JSONB 状态表 + Advisory Lock 与节点观测仓储
│   └── api/                                 /workflow/runs/{id}/result、/validate、/report.md 等接口
├── supervision/                             Supervisor 路由裁决与故障分类
│   ├── application/                         SupervisorAgent、规则/Shadow/Guarded 策略与失败分类器
│   ├── adapters/                            Jev 顾问与观测落库
│   └── api/                                 决策观测统计接口
├── mcp/                                     零中间件独立 MCP Server
│   ├── server.py                            stdio MCP 协议服务封装
│   └── tools.py                             4 个标准化科研工具（共享 discovery.py 发现引擎）
├── experiments/                             显式授权的隔离实验计划、Docker 执行与结果收集
├── venue_catalog/                           CCF / ICORE 顶会期刊评级库、Redis 缓存与名称归一化
├── bootstrap/                               依赖注入与装配
│   ├── api_dependencies.py                  FastAPI 依赖装配（显式注入 RepairLoop 等）
│   ├── worker_factories.py                  各异步 Worker 装配工厂
│   ├── workflow_store.py                    PostgreSQL 状态存储装配
│   └── factories/                           各 Agent 与 LLM/规则组件工厂
├── shared/                                  跨领域基础设施
│   ├── database/                            SQLAlchemy Async 引擎与会话管理
│   ├── messaging/                           RabbitMQ 连接管理与死信重放
│   ├── cache/                               Redis 客户端
│   ├── llm/                                 Qwen 客户端、调用观测与 Token 统计
│   ├── http/                                熔断器、限流器与指数退避重试
│   └── config.py / resources.py / redaction.py  配置、本机资源探测与敏感信息脱敏
├── api/                                     FastAPI 网关与 Web 工作台
│   ├── auth.py / rate_limit.py / audit.py   鉴权、限流、审计与 Prometheus 指标
│   ├── health.py / resources.py             存活/就绪探针与资源预算准入
│   └── workbench_assets/                    前端工作台静态资源（HTML/CSS/MJS）
└── cli/                                     进程入口与运维命令
    ├── run_mcp_server.py                    stdio MCP Server 启动入口
    ├── run_daily_digest.py                  日报生成与调度入口
    ├── run_*_worker.py                      文献/代码/完成/死信/恢复/实验 Worker 入口
    └── import_* / cleanup_* / release_acceptance.py  评级导入、工作区清理与发布验收 CLI
```

主要技术：

- FastAPI、Pydantic v2、SQLAlchemy 2、Alembic
- 纯 Python 状态机、ReAct、内层双有界 Agent Harness、MCP、Qwen、可选 Jev 策略
- PostgreSQL、RabbitMQ、Redis
- GitHub REST API、OpenAlex、Semantic Scholar
- Docker、Prometheus、Grafana、Alertmanager
- uv、pytest、Ruff、basedpyright、GitHub Actions

### 幂等键

主流程的幂等键采用 `阶段.动作:任务ID[:额外标识]`。例如任务 `42` 的文献派发是
`literature.dispatch:42`，选文是 `paper.select:42`，第一次代码执行和验证分别为
`code.execute:42:1` 和 `validation.execute:42:1`。文献消费用
`literature.consume:42:<message_id>` 识别同一条消息。文献和代码任务消息在
RabbitMQ 的 `idempotency-key` Header 中带上该值，数据库使用各阶段原有的唯一约束查重。
文献和代码任务使用 PostgreSQL Outbox/Inbox 与 RabbitMQ 持久化 quorum queues 协作，支持可靠派发和消费去重。
新工作流的 Checkpoint 定位键是 `workflow.thread:42`，已有 `literature-run:42`
断点可继续恢复。

## 快速启动

需要安装 Docker、Docker Compose 和
[uv](https://docs.astral.sh/uv/)。

```bash
git clone https://github.com/starrysky123321/module-agent.git
cd module-agent

cp .env.example .env
uv sync
docker compose up -d --build
```

检查服务：

```bash
docker compose ps
curl http://127.0.0.1:8000/api/health/ready
```

常用入口：

- 研究工作台：<http://127.0.0.1:8000/>，支持创建任务、选择论文、查看进度与导出记录；
- OpenAPI：<http://127.0.0.1:8000/docs>
- RabbitMQ：<http://127.0.0.1:15672>
- Prometheus：<http://127.0.0.1:9090>
- Grafana：<http://127.0.0.1:3000>

OpenAlex、Semantic Scholar、GitHub、Qwen 和 Jev 等外部能力通过 `.env` 配置。
没有配置某项可选能力时，系统会使用规则实现或关闭相应功能。

## 跑一次完整流程

打开研究工作台，填写主题与筛选条件并启动任务。检索结束后，勾选论文继续进入代码阶段，
页面会显示仓库来源证据、固定 commit 和验证报告。默认使用静态验证；配置好的 Docker
沙箱可显式启用语法检查，但不会自动训练论文模型，流程完成也不表示论文实验指标已复现。
已有任务可通过 ID 重新打开；
侧栏的最近任务只记录当前浏览器打开过的任务。生产环境的 API Token 可在右上角
“连接设置”中输入，仅保存在当前页面内存里。

创建任务前会检测当前 Agent 服务可见的 CPU、内存、GPU 和磁盘剩余空间，再由用户选择
资源预算。Docker/WSL 内看到的是当前环境的资源，其他 Worker 节点不在本次探测范围内。
预算随 checkpoint 保存：CPU、内存和临时空间在沙箱执行时限制；代码工作区按任务汇总
用量、超限终止，属于监测式限额，可能短暂超限。GPU 按设备选择，暂不提供显存份额限制。
多篇论文的带预算沙箱检查逐篇执行，避免并发倍增资源。磁盘预算不包含数据库与日志。

项目提供了完整 API 验收命令。它会创建文献任务、等待检索、选择排名靠前的论文、
运行 Code Agent 和静态 Validation，最后输出每个阶段的耗时和最终结果。

```bash
uv run python -m module_agent.cli.run_release_acceptance \
  --topic "graph attention networks for node classification" \
  --keyword "graph attention network" \
  --max-results 3 \
  --paper-count 1
```

这条验收命令不会安装论文依赖，也不会运行论文实验。需要手动控制论文选择或验证策略
时，可以直接使用 OpenAPI 页面调用 `/api/literature`、`/api/workflow`、
`/api/code` 和 `/api/validation` 接口。

## 实验试跑（命令行预览）

提供独立的 M5/MNIST 短程实验入口，按“准备代码和数据 → 冻结计划 → 指纹确认 →
受控执行 → 独立评测”运行。训练断网，代码和数据只读，结果单独保存；支持总超时、
Ctrl+C 停止和本地状态查询，不会自动下载数据或安装依赖。

```bash
uv run python -m module_agent.cli.run_experiment --help
```

该入口需要操作员侧可用的 Docker 和已经准备的 GPU 环境镜像，未接入工作台按钮或
LangGraph 主流程。已完成一次 M5/MNIST 两轮真实 GPU 试跑，短程实验完成不等于论文指标复现成功。

## 质量与安全边界

- 生产环境支持 Bearer Token、Redis 限流、审计日志和文件式 Secret；
- 应用容器使用非 root 用户和只读根文件系统；
- PDF 下载限制地址、重定向、大小、页数、解析时间和内存；
- Code Workspace 与沙箱路径都进行越界检查；
- RabbitMQ 使用持久化 Quorum Queue，完成事件支持有界重放；
- PostgreSQL 重启后 completion worker 可以重建 LangGraph 连接池；
- 当前自动化回归为 1100+ tests，覆盖率保持在 85% 以上。

运行本地检查：

```bash
uv run pytest -q --cov=module_agent --cov-fail-under=80
uv run ruff check src tests
uv run basedpyright src --level error
uv run alembic check
docker compose config --quiet
```

## 当前边界

账户、研究画像、反馈和日报已按用户管理；现有工作流和 ReAct 轨迹等接口尚未全面实现
按用户归属与隔离，不应将其视为完整的多租户隔离。系统生成的
复现代码属于需要继续验证的候选产物，不会冒充论文官方实现。官方仓库识别、检索质量
和复现完整度还需要通过更多真实研究任务持续评估。

如果把项目继续向产品方向推进，下一阶段会重点建立真实论文评测集，量化文献
Precision/Recall、官方仓库识别准确率、验证拦截率、端到端时延和模型成本。
