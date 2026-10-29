# Travel Maker

一个基于 Python、LangGraph 和 FastAPI 的旅行 Agent 项目，目标是提供可信、可恢复、能持续理解用户偏好的行程规划体验。

## 当前状态

- 文档版本：v0.4，2026-10-29。
- 阶段：P0-00 规格与 P0-01 工程已验收，R01 已复审关闭；下一节点 P0-02，业务实现未开始。
- 已建立最小 FastAPI / React 工程、独立 PostgreSQL / Redis、健康检查、空迁移基线和两条运行路径；尚无账户、行程或 Agent 业务，未验证真实模型与外部旅游服务。
- 已确定方向：Python、LangChain / LangGraph、FastAPI、JavaScript / TypeScript；账密账户、历史行程与偏好；Redis；本机与 Docker；三线协作与受控 Leader–Worker，后续可能部署 Render。
- 新增工程目标：薄 Harness、统一工具执行与应用级授权、上下文压缩、父子预算、调用账本、执行轨迹工作台与可重复评测。
- 本版补齐：P0 原始聊天消息持久化，P1 摘要不删除业务原文，P2 精选资源受控导入、审核发布与版本更新。
- P0 建单 Agent/固定工作流基线，P1 实现 Leader + Web 研究子 Agent 及恢复，P2 完成 Leader + Web / RAG / Planning 三类 Worker。具体版本、提供方覆盖和效果尚需验证，不将设计目标计为已实现。
- 开发入口：P0 字段、页面、表约束、接口/状态与固定样例见 [07 实施规格](docs/07-P0实施规格与固定样例.md)。实际状态以 [进度看板](docs/05-开发里程碑与进度追踪.md) 为准，凭据与依赖以 [开发准入](docs/04-外部依赖与开发准入.md) 为准。

## 产品主线

账密登录 → 输入需求与读取明确偏好 → Leader 澄清并派工 → Web、P2 RAG 与初步规划框架有界并行 → Leader 汇合依据与查询候选事实 → 最终规划 → 补查与规则体检 → 保存到个人历史／形成修改提案 → 展示来源、风险与可恢复进度。

示例：

> 帮我安排杭州三天行程，预算每人 3000 元，带老人，少走路，周一出发。

系统需要识别真实日期、住宿与交通等必要条件，用可追溯的事实支持安排，展示无法核验的部分，并允许用户继续调整。

## 文档导航

| 文档 | 内容 |
| --- | --- |
| [初版设计方案](docs/01-初版设计方案.md) | 产品与总体架构、Leader–Worker、账户、存储、上下文、工具、恢复及部署 |
| [开发路线与验收](docs/02-开发路线与验收.md) | P0/P1/P2 边界、账户与 Agent 验收、故障矩阵、评测及能力交付清单 |
| [Agent 执行与岗位能力设计](docs/03-Agent执行与岗位能力设计.md) | 委托与汇合、薄 Harness、压缩、权限、预算、调用账本、轨迹、产物与 JD 证据映射 |
| [外部依赖与开发准入](docs/04-外部依赖与开发准入.md) | 设计就绪边界、Key 与账号台账、申请入口、各阶段准入和依赖验收 |
| [开发里程碑与进度追踪](docs/05-开发里程碑与进度追踪.md) | M0～M5 里程碑、P0/P1/P2 逐节点依赖与验收、唯一实施状态看板及日志 |
| [对话记忆与精选资源入库](docs/06-对话记忆与精选资源入库.md) | 原始消息、摘要与 Checkpoint 边界；精选资源解析、向量化、审核发布与增量更新 |
| [P0 实施规格与固定样例](docs/07-P0实施规格与固定样例.md) | P0-00 页面/字段/表约束、API/状态/错误、认证配置、参考 Schema 和固定样例 |
| [本地开发与 Compose 运行](docs/08-本地开发与Compose运行.md) | 安装、配置、本机与完整 Compose 启动、迁移、检查、故障复现与停止 |
| [P0-01 实施报告](docs/implementation-reports/P0-01-实施报告.md) | 代码交付、实际验证证据、限制及主会话审查入口 |
| [P0-01 R01 修复报告](docs/implementation-reports/P0-01-R01-修复报告.md) | Nginx 动态 DNS、隔离地址变化回归及复审证据 |

## 当前工程运行

在项目根目录用 PowerShell 执行：

```powershell
./scripts/setup-local.ps1
docker compose --profile full build
docker compose --profile full up -d --wait
docker compose exec -T backend alembic upgrade head
docker compose exec -T backend alembic current
Invoke-RestMethod http://localhost:8080/api/health/ready
```

打开 [连接状态页面](http://localhost:8080)，页面真实读取健康 API。存活检查 `/api/health/live` 返回 200；就绪检查 `/api/health/ready` 实际查询 PG/Redis，依赖失败返回 503。迁移当前只建立 `0001_baseline` 与 Alembic 版本表，不创建业务表。停止用 `docker compose --profile full stop`，保留独立数据卷。完整的本机开发路径、端口与停止方法见 [运行说明](docs/08-本地开发与Compose运行.md)。

实施自测覆盖本机和完整 Compose 的连接、依赖故障及恢复、配置负例、前端类型/构建和规格校验；R01 已改为 Docker DNS + 共享 upstream 自动解析后端地址，隔离回归验证 IP 确实变化且不重启或 reload Nginx，详见 [修复报告](docs/implementation-reports/P0-01-R01-修复报告.md)。主会话已独立复跑并通过 [复审](docs/reviews/P0-01-R01-复审报告.md)，P0-01 已验收；完整 M1 尚未实现或验收。

## 初版技术建议

| 部分 | 选择 |
| --- | --- |
| 后端 | Python、FastAPI、Pydantic |
| Agent 编排 | LangGraph StateGraph；固定流程到受控 Leader–Worker 渐进交付 |
| 执行策略 | 薄 Harness：ToolExecutor、ContextBuilder、子任务分发、预算与追踪端口 |
| 模型、工具与检索适配 | LangChain，隔离具体模型提供方 |
| 数据访问 | SQLAlchemy、Alembic |
| 持久化 | PostgreSQL：业务数据、原始聊天消息、任务与事件；P1 摘要及 Checkpoint |
| 登录 | 用户名 + 密码；PostgreSQL 保存账户和密码哈希，Redis Session + HttpOnly Cookie |
| 高频短期状态 | Redis：Session、工具查询缓存、登录与接口限流 |
| Web 攻略检索 | 优先适配 Tavily Search / Extract；目标平台覆盖按实测记录 |
| 知识检索 | PostgreSQL + pgvector，P2 检索用户历史经验与精选资源；明确偏好直接读取 |
| 前端 | React + TypeScript + Vite |
| 长任务 | 独立 Python Worker + 持久任务记录 |
| 前后端通信 | REST + SSE，保留状态查询作为恢复入口 |
| 观测与评测 | 持久轨迹、任务产物清单、开发者执行视图、固定案例及对照实验 |
| 本地运行 | 本机调试 + Docker PostgreSQL / Redis，并提供完整 Compose 运行方式 |
| 云端方向 | 后续 Render：Static Site、Docker Web Service、Background Worker、Postgres、Key Value |

本批 Python 3.12.15、Node 24.13.0 及工程依赖已锁定到 backend/uv.lock、frontend/package-lock.json；模型和 Embedding 版本仍留到对应节点验证。后续 API 与 Worker 的镜像复用属于设计目标，本批没有独立 Worker；Redis 不替代持久任务、Checkpoint、硬额度账本或行程数据库。

Agent Worker 是逻辑角色，后台 Python Worker 是运行进程；多个子 Agent 可以在同一后台进程内有界异步执行，不要求拆微服务。Leader 统一委托和结果接受，Worker 独立上下文与只读研究权限，最终版本由业务服务集中提交。

## 第一里程碑

**账密登录 → 手动偏好 → 杭州三天 → 受控攻略研究与真实地点 → 生成与体检 → 个人历史 → 多轮修改与压缩 → 后台 Worker 重启恢复 → 查看执行轨迹。**

P0 完成业务基线、已用执行接口、基础轨迹与评测；P1 完成最小 Leader + Web 子 Agent、上下文压缩、持久执行与工作台，达成第一里程碑。P2 接入私有历史经验和精选资料 RAG、确认后记忆及独立 Planning Worker，完成三类 Worker 的协作与对照评测。只读分享、行中增强和 MCP 后续扩展。

P0-00 已完成规格校验，结果见 [校验记录](docs/validation/P0-00-规格校验记录.md)；[复审](docs/reviews/P0-01-R01-复审报告.md) 已关闭首轮 R01 并验收 P0-01，下一节点为 P0-02（业务持久化与归属），当前未开始，具体状态见 [唯一进度看板](docs/05-开发里程碑与进度追踪.md)。高德已由用户申请、真实调用待验证；主模型与 Tavily 的提供方/凭据情况待确认，Embedding 到 P2 再落实。这些依赖不阻塞工程、账户和规则内核。

## 设计原则

1. 模型负责理解和生成；明确的时间、预算与权限规则由代码执行。
2. 数据缺失、未命中和上游故障分别表达，不编造已核验的事实。
3. 行程资产、原始聊天、生成任务、工作摘要、恢复状态与长期记忆分别管理；压缩不删除原始业务消息。
4. Checkpoint 与任务调度协作提供恢复能力，外部副作用仍需幂等。
5. 新建结果先形成草稿；修改已有行程先呈现差异，再按用户授权提交。
6. 每个阶段以可演示的业务链路和明确验收为交付单位。
7. 三线可并行准备，最终行程必须在证据汇合后生成；来源热门或相关不等于事实真实。
8. 明确偏好从结构化存储读取；历史经验按用户范围检索，未出行的计划不自动视为满意体验。
9. 子 Agent 有明确交付契约、独立状态和收敛的权限与预算；并发不绕过任务归属和版本条件。
10. 用真实轨迹、故障恢复和同条件评测证明能力；历史查看、记录重放和真实重跑分别表述。

## 岗位能力与范围

重点体现 Agent Loop、上下文工程、受控多 Agent、可靠 Runtime、可观测性和应用级最小权限。对应能力必须有代码、运行和验收证据后才能作为已完成经历；本期不实现无界 Swarm、递归委托、完整 Coding Workspace、端云执行迁移或标准化身份中心，不以 Docker 部署或账密登录替代这些专项能力。

## 参考项目

本方案参考 [1z5/travel-planner](https://github.com/1z5/travel-planner) 的行程生成、事实核验、确定性体检、机械修复与行中重规划思想。

参考源码基线为 `0761e1c3d3d1116d8ff7cc2d8aae3dd37a501dd0`（2026-10-28）。原项目分析是静态源码与配置分析，不代表本项目已实现相同能力，也不代表真实外部服务或生产环境已经通过验收。
