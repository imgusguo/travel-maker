# Travel Maker 本地开发与 Compose 运行

更新：2026-10-30 ｜ 运行范围：P0-01 与 P0-02（均已验收）

P0-01 与 P0-02 已验收；P0-02 两项问题通过 [独立复审](reviews/P0-02-R01-R02-复审报告.md) 关闭，当前 head=0003_run_result_source，P0-03 未开始。当前只有连接状态页面和健康 API，15 张业务表与仓储不代表注册登录、历史或规划业务可用。唯一状态见 [05](05-开发里程碑与进度追踪.md)，原实施/修复报告保留提交时记录。

## 1. 前置条件与配置

在 PowerShell 7 中进入项目根目录：

```powershell
Set-Location C:\Users\gqs\Documents\CODE\github\travel-maker
uv --version
uv python find 3.12
node --version
npm --version
docker version
docker compose version
Get-NetTCPConnection -State Listen | Where-Object LocalPort -in 8000,5173,55432,56379,18000,8080
docker ps -a --format '{{.Names}} | {{.Ports}} | {{.Status}}'
./scripts/setup-local.ps1
```

实测使用 Python 3.12.15、uv 0.12.23、Node 24.13.0、npm 11.6.2、Docker Engine 29.9.2、Compose 5.6.1。Python 的实际运行时位于 `C:\Users\gqs\AppData\Roaming\uv\python\cpython-3.12.15-windows-x86_64-none\python.exe`；系统 `python` WindowsApps 别名不可用，`py -3.12` 也不能直接找到此运行时。不需要修改系统 PATH。若本机没有对应版本，可执行 `uv python install 3.12.15`；前端按 `.node-version` 配置 Node，使用 npm，不混用多个包管理器。

setup 脚本从 [.env.example](../.env.example) 创建被忽略的根目录 `.env`，为 PG/Redis 分别生成 32 字节随机值，以十六进制编码；已有 `.env` 原样保留。不将实际值复制到聊天、报告或浏览器。Compose 使用生成的无 URL 保留字符口令；若手工更换为含特殊字符的口令，必须同时正确处理 DSN 编码及 Compose Redis 配置，当前脚本不提供这种手工轮换路径。已存在数据卷时，修改 `.env` 不会自动修改数据库中的密码。

配置优先级：进程环境变量覆盖 `.env`；后端默认读取绝对项目根目录 `.env`，`TM_ENV_FILE` 可显式选择其他文件。`DATABASE_URL`、`REDIS_URL` 必填，拒绝错误协议、空口令、占位符、非法端口和 URL 参数。错误只输出字段名。`.env` 中的非后端配置项允许忽略；这不是业务请求的未知字段策略。

`APP_ENV` 为 development/test/production，`DATA_MODE` 为 REAL/FIXTURE；本批 REAL 仅表示直接检查基础设施，未调用真实旅游提供方。FIXTURE 时页面另有样例提示。`FRONTEND_ORIGIN` 为单个精确 HTTP Origin；健康 API 仅允许 GET。后续 Cookie/CSRF/认证接口在 P0-03 实现。

## 2. 本机开发路径

先只启动项目基础设施：

```powershell
docker compose up -d --wait postgres redis
Push-Location backend
uv sync --frozen
uv run --frozen alembic upgrade head
uv run --frozen alembic current
uv run --frozen python -m app.serve
```

后端占用当前终端，在另一个根目录终端启动前端：

```powershell
Set-Location C:\Users\gqs\Documents\CODE\github\travel-maker
Push-Location frontend
npm ci
npm run dev
```

浏览器打开 [开发页面](http://localhost:5173)。API 为 [存活检查](http://localhost:8000/api/health/live) 和 [就绪检查](http://localhost:8000/api/health/ready)，OpenAPI 位于 [API 文档](http://localhost:8000/docs)。

后端本机入口 `app.serve` 明确选择 Windows SelectorEventLoop，兼容 Psycopg 异步连接；不要在 Windows 上替换成默认 Uvicorn 事件循环。单 API 进程，不启用多 Worker，也不启用自动重载。修改 Python 后用 Ctrl+C 关闭，再执行启动命令。`API_PORT` 默认 8000；改变它时还需修改根 `.env` 的 `API_PROXY_TARGET`，并重启 Vite。

浏览器始终用同源相对 `/api`；Vite 将其代理至根 `.env` 的 `API_PROXY_TARGET=http://127.0.0.1:8000`。这个地址只供 Vite 服务端使用，不打包成前端凭据或公开连接串。浏览器统一使用 `localhost`；PG/Redis 和 Vite 至 API 的内部传输使用 IPv4 回环，避免 Windows IPv6 回退超时。

停止：两个终端分别 Ctrl+C，然后在根目录执行：

```powershell
docker compose stop postgres redis
```

## 3. 完整 Compose 路径

在根目录执行；此路径独立于本机 Python/npm 进程：

```powershell
docker compose --profile full build
docker compose --profile full up -d --wait
docker compose exec -T backend alembic upgrade head
docker compose exec -T backend alembic current
docker compose ps --all
Invoke-RestMethod http://localhost:8080/api/health/ready
```

浏览器打开 [Compose 页面](http://localhost:8080)。Nginx 提供 Vite 构建的静态文件，`/api` 转发到 Docker 网络内 `backend:8000`；不把容器服务名当成浏览器可解析地址。后端另提供宿主调试入口 [localhost:18000](http://localhost:18000/api/health/ready)。容器内固定 API 端口 8000，对外映射 18000，与本机 API 8000 可同时运行。开发与 Compose API 连接同一套本项目基础设施，P0-01 只有无业务写入的健康路由，不能据此声明未来多 API 实例执行安全。

R01 修复后的 Nginx 1.28.0 使用 `upstream travel_maker_api`、共享 `zone`、`server backend:8000 resolve` 和 Docker 内部 resolver `127.0.0.11`。DNS 缓存 `valid=2s`、解析超时 2 秒；不带 URI 后缀的 `proxy_pass` 保留原 `/api` 路径及查询串。后端地址更新无需人工 reload Nginx。隔离回归约定：服务名直接访问新后端成功后，15 秒内代理自动恢复，并核对原前端容器、Nginx master/worker 进程均未变化。这是本地回归窗口，DNS 持续故障或后端未就绪时不保证可用，更换过程中正在处理的请求仍可能失败。

已有前端容器需要部署一次新配置，不能只修改工作区文件后复用旧容器；后续后端换 IP 不要求联动重建前端：

```powershell
docker compose --profile full build frontend
docker compose --profile full up -d --no-deps --force-recreate frontend
docker compose exec -T frontend nginx -v
docker compose exec -T frontend nginx -t
```

迁移是显式运维步骤，健康探测不替代迁移。`0001_baseline`、已应用的 `0002_p0_persistence` 及其冻结辅助 SQL 保持原样；0002 创建 15 张业务表，当前 head `0003_run_result_source` 替换引用检查函数，要求 TRIP_DRAFT 的版本来源与当前 run 一致，不增删表或清空数据。`upgrade head` 可重复执行，`alembic check` 核对 metadata 无差异。运行前须重建 backend 镜像，使容器包含新迁移。核对方式：

```powershell
docker compose exec -T postgres psql -U travel_maker -d travel_maker -c 'SELECT version_num FROM alembic_version;' -c '\dt'
docker compose exec -T backend alembic check
```

如果 Docker 构建阶段访问 Docker Hub 鉴权端点超时，可先通过 Docker 引擎预拉取固定镜像再重新构建；本机本次这样恢复成功，未修改系统代理或 Docker 全局配置：

```powershell
docker pull python:3.12.15-slim-bookworm
docker pull node:24.13.0-bookworm-slim
docker pull nginx:1.28.0-alpine
docker pull ghcr.io/astral-sh/uv:0.12.23
docker compose --profile full build
```

停止全部本项目容器：

```powershell
docker compose --profile full stop
```

需要移除本项目容器和网络时可使用 `docker compose --profile full down`，不附加 `-v`。保留数据卷，不运行全局 prune。

## 4. 地址、隔离和数据

| 服务 | 宿主地址/端口 | 容器/卷 | 依赖及保存位置 |
| --- | --- | --- | --- |
| 本机 API | localhost:8000；监听 127.0.0.1 | backend/.venv | PG + Redis；进程结束释放连接 |
| Vite | localhost:5173 | 无 | 代理本机 API；浏览器无 DB/Redis 凭据 |
| PostgreSQL | 127.0.0.1:55432 | travel-maker-postgres / travel-maker-pgdata | travel_maker 数据库/用户，容器内 /var/lib/postgresql/data |
| Redis | 127.0.0.1:56379 | travel-maker-redis / travel-maker-redisdata | 容器内 /data，AOF，128 MiB，noeviction，启用口令 |
| Compose API | localhost:18000 | travel-maker-backend | Docker 内 postgres:5432 / redis:6379 |
| Nginx 前端 | localhost:8080 | travel-maker-frontend | 静态文件及 /api 反向代理 |

Compose 项目和网络为 `travel-maker` / `travel-maker_default`。全部宿主发布端口绑定回环。容器、网络、卷均独立，不复用 bd-agent、zhanggui 等项目服务。卷实际存储在 Docker Desktop Linux VM 的 Docker 卷目录，不是 Windows 项目目录。Redis 当前没有业务 Session 数据；后续键前缀与撤销逻辑在对应节点实施。

镜像使用明确版本，实际拉取 digest 见 [镜像证据](validation/p0-01/image-digests.txt)。Python 与 Node 镜像和本机版本对齐，PostgreSQL 16 暂不启用 pgvector；Redis 7.4 提供后续 Session/缓存/限流基础。Nginx 是静态文件及代理服务。没有使用 latest，也未增加 Worker/队列/云服务。

## 5. 检查与故障复现

服务正常时，在根目录执行：

```powershell
./scripts/verify-runtime.ps1
Push-Location backend
uv run --frozen pytest -q
Pop-Location
Push-Location frontend
npm run typecheck
npm run build
npm audit
Pop-Location
uv run --no-project --python 3.12 --with jsonschema==4.26.0 python docs/validation/verify_p0_contracts.py
```

测试套件中的集成测试连接本项目真实 PG/Redis，需要先运行基础设施并正确生成 `.env`。只检查配置负例时可以在 backend 执行 `uv run --frozen pytest tests/test_config.py -q`，不要求真实依赖。

P0-02 的两个持久化测试文件通过本项目 PostgreSQL 管理连接创建 `tm_p002_test_<12位随机十六进制>` 数据库。分别测试空库直接到 head、0001 增量到 head、含合法数据的 0002 增量到 0003、重复升级；数据工厂显式标记 FIXTURE。每次运行在 finally 中仅删除本次确实创建且命名匹配的临时库，不对项目库 TRUNCATE、降级或清空，不删除数据卷。该测试需要当前 travel_maker 用户的建库权限；当前本地容器已具备，不代表生产角色应具备这种权限。

```powershell
Push-Location backend
uv run --frozen pytest tests/test_persistence.py tests/test_persistence_review_fixes.py -q
Pop-Location
```

完整后端套件当前 102 项，其中 81 项为持久化测试，包含 11 组独立 PG 连接竞争。新增 3 组用第三连接锁住 trip，并通过 pg_stat_activity 确认两个请求都阻塞在 CAS 后才释放，覆盖同动作同内容、同动作异内容、不同动作；不替换仓储方法或 Mock 返回。证据默认写入 `.local/p0-02-db-tests.json`，可通过进程环境 `TM_PERSISTENCE_EVIDENCE` 指定，不包含连接密码。只跑修复回归可用 `uv run --frozen pytest tests/test_persistence_review_fixes.py -q`，预期 9 项通过。若进程被强制终止，按该次证据中的 created_databases/cleaned_databases 核对残留，不按库名前缀批量删除。0002/0003 的 downgrade 明确禁用；生产回退策略本批未实现。0003 校验后续写入，不自动修复迁移前的错误来源记录；本项目库升级时 15 张业务表均为空。

以下故障检查会短暂停止本项目 PostgreSQL/Redis，并在 finally 中恢复；不要在另一个会话同时修改这些服务。默认不注入故障，必须显式给出开关：

```powershell
./scripts/verify-runtime.ps1 -BaseUrls @('http://localhost:8000','http://localhost:5173','http://localhost:18000','http://localhost:8080') -FaultInjection
```

只审查 Compose 时，可把 BaseUrls 改成 `@('http://localhost:18000','http://localhost:8080')`。脚本校验存活始终 200、健康依赖返回 200、单个/双依赖不可用返回 503 且逐项状态真实，恢复后重新为 200，证据默认写入被忽略的 `.local/runtime-verification.json`。若脚本或终端被强制终止，手动执行 `docker compose up -d --wait postgres redis` 恢复。页面状态是最近一次请求的快照，服务变化后点击“重新检查”。

后端地址变化是单独的回归，不能由 PG/Redis 故障测试替代：

```powershell
uv run --project backend --frozen python scripts/verify_proxy_dns.py --evidence .local/proxy-dns-verification.json
```

该脚本使用已构建的项目镜像，在唯一命名的临时 bridge 网络内运行两个无凭据、无数据库的 HTTP 桩及一个前端。旧后端仍占 IP 时先分配新后端 IP，再移除旧容器，保证二者地址不同；别名均为 `backend`。桩显式返回 FIXTURE，逐字回显含转义字符、重复参数、空值的请求目标。验证初始代理、直接访问新服务名、15 秒内自动恢复和连续 3 次成功，核对配置哈希、镜像及 Nginx 进程未变化。失败退出 1，证据记录实际原因；finally 仅清理本次唯一名称且标签匹配的临时资源，不操作项目容器或数据卷，不进行全局 prune。这是代理基础设施测试，不是业务端到端验收。

脚本使用 Python 标准库和本机 Docker，不引入额外依赖。若进程被强制终止，按证据中的 `temporary_containers`、`temporary_network` 和该次运行标签检查遗留资源后逐一清理。实际 Compose 重建时若 IP 被复用，只能记为重建检查，不能取代本脚本的地址变化断言。集成 pytest 和迁移必须在 PG/Redis 故障注入完成、服务恢复后执行，或在故障注入之前完成；不要并行运行。

配置缺失的容器负例（预期退出码 2，不输出原始值）：

```powershell
docker compose run --rm --no-deps -e DATABASE_URL= backend python -m app.serve
```

不要把 `docker compose config` 的完整输出或 `docker inspect` 的环境变量贴到报告中，它们可能包含本地口令；校验 Compose 使用 `docker compose config -q`。本批自测与独立审查分开记录，不宣称 M1 或生产就绪。
