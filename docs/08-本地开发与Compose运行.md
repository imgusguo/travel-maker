# Travel Maker 本地开发与 Compose 运行

更新：2026-11-01 ｜ 运行范围：P0-01～P0-05 已验收，P0-06 待验收，真实能力部分待补齐

P0-01～P0-05 已验收，当前 head=0004_execution_usage，P0-06 新增最小用量预占与审计字段，[独立审查](reviews/P0-06-代码审查报告.md) 发现 R01/R02 两项 P2，待修复复审。P0-04 十个偏好与个人历史 API 通过 [独立审查](reviews/P0-04-代码审查报告.md)，原 [实施报告](implementation-reports/P0-04-实施报告.md) 保留提交时状态。前端仍为连接状态页；规划流程未实现，P0-05 纯领域内核通过 [独立复审](reviews/P0-05-R01-R02-复审报告.md)。本期工程及提供方部分结果见第 9 节，模型真实结构化能力未通过；唯一状态见 [05](05-开发里程碑与进度追踪.md)，原报告保留历史记录。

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

setup 脚本从 [.env.example](../.env.example) 创建被忽略的根目录 `.env`，为 PG/Redis 分别生成 32 字节随机值，以十六进制编码；已有 `.env` 的配置/口令保留，缺少的新签名项按下文追加。不将实际值复制到聊天、报告或浏览器。Compose 使用生成的无 URL 保留字符口令；若手工更换为含特殊字符的口令，必须同时正确处理 DSN 编码及 Compose Redis 配置，当前脚本不提供这种手工轮换路径。已存在数据卷时，修改 `.env` 不会自动修改数据库中的密码。

P0-04 新增独立 `CURSOR_SIGNING_KEY`（32 字节随机值的 64 位十六进制），必填且仅后端使用。重新执行 `./scripts/setup-local.ps1` 会只追加缺失的签名密钥，已有配置/口令不覆盖；再次执行不改变已有密钥。示例占位符不可直接运行。签名密钥不复用数据库/Redis 密码、不进入前端或公开游标；本机及 Compose 使用同一配置。轮换只会使旧历史游标返回 422，应从第一页重新查询，不会恢复或撤销登录。

配置优先级：进程环境变量覆盖 `.env`；后端默认读取绝对项目根目录 `.env`，`TM_ENV_FILE` 可显式选择其他文件。`DATABASE_URL`、`REDIS_URL` 必填，拒绝错误协议、空口令、占位符、非法端口和 URL 参数。错误只输出字段名。`.env` 中的非后端配置项允许忽略；这不是业务请求的未知字段策略。

`APP_ENV` 为 development/test/production，`DATA_MODE` 为 REAL/FIXTURE；REAL 表示使用真实基础设施，未调用真实旅游提供方。`ALLOWED_ORIGINS` 为 JSON 精确 Origin 列表，未设置时回退到单个 `FRONTEND_ORIGIN`；Cookie/CORS 凭据不使用星号。Compose 使用独立 `COMPOSE_FRONTEND_ORIGIN`/`COMPOSE_ALLOWED_ORIGINS`（默认 localhost:8080），本机默认 localhost:5173。`COOKIE_SECURE=false` 仅用于本地 HTTP；production 配置强制 true 且所有允许 Origin 为 HTTPS。默认 Session 绝对 604800 秒、空闲 1800 秒，允许用更短配置测试过期。现有 `.env` 不自动改写，新增项可采用默认值或手工按示例加入。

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

Compose 项目和网络为 `travel-maker` / `travel-maker_default`。全部宿主发布端口绑定回环。容器、网络、卷均独立，不复用 bd-agent、zhanggui 等项目服务。卷实际存储在 Docker Desktop Linux VM 的 Docker 卷目录，不是 Windows 项目目录。Redis 已实现 Session/限流，键前缀与持久撤销见第 6 节；它不是原始消息或历史行程的权威存储。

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

完整后端套件当前 370 项：P0-04 已验收 199 项保留，P0-05 首轮 121 项领域专项加 R01/R02 新增 50 项，领域共 171 项。原持久化 11 组加 P0-04 的 6 组，共 17 组独立 PG 连接竞争。其中 P0-02 修复的 3 组用第三连接锁住 trip，并通过 pg_stat_activity 确认两个请求都阻塞在 CAS 后才释放，覆盖同动作同内容、同动作异内容、不同动作；不替换仓储方法或 Mock 返回。证据默认写入 `.local/p0-02-db-tests.json`，可通过进程环境 `TM_PERSISTENCE_EVIDENCE` 指定，不包含连接密码。只跑修复回归可用 `uv run --frozen pytest tests/test_persistence_review_fixes.py -q`，预期 9 项通过。若进程被强制终止，按该次证据中的 created_databases/cleaned_databases 核对残留，不按库名前缀批量删除。0002/0003 的 downgrade 明确禁用；生产回退策略本批未实现。0003 校验后续写入，不自动修复迁移前的错误来源记录；本项目库升级时 15 张业务表均为空。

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

## 6. P0-03 认证接口与复现

后端提供 POST `/api/auth/register`（201，不自动登录）、POST `/api/auth/login`（200，Cookie 与 CSRF）、GET `/api/me`（200，用户与 CSRF）、POST `/api/auth/logout`（204）、POST `/api/me/password`（204，所有旧会话失效）。前端未新增账户页面。密码/哈希不进入投影或错误，CSRF 只在登录/me 返回，不能放 URL。敏感响应 no-store；CORS 凭据仅放行精确 Origin，允许读取 Retry-After。

写请求必须带允许的 Origin 和 `Content-Type: application/json`；注册/登录另带 `X-Travel-Client: web`；会话写请求另带绑定该会话的 `X-CSRF-Token`。无正文退出也必须带 JSON Content-Type。跨端口 fetch 需要 `credentials: 'include'`，Vite/Nginx 同源 `/api` 沿用相同 Cookie。

已有有效 Cookie 时，登录/注册也需要当前 CSRF；过期/无效 Cookie 不阻止重新登录，仍执行公开写策略。请求体格式错误返回 ApiError/422，不回显输入。

Session 默认绝对 7 天、空闲 30 分钟，刷新不能越过绝对期限；每个受保护请求同时验证 Redis、PG 撤销/账户状态/auth_version。Redis 不可验证为 503，不从 PG 重建。退出先 PG 撤销，Redis 删除失败仍可 204，PG 撤销失败为 503；改密使所有旧版本立即失效。库连接、Cookie 与配置的具体顺序及竞争证据见实施报告。

限流使用首请求开启的固定窗口：登录 IP 900 秒 10 次、规范化用户名 900 秒 5 次失败、受保护接口每用户 60 秒 60 次。IP 包括成功和被用户名限流拒绝的登录；成功不清零已有失败。用户名原子失败数+在途预约防并发穿透，也可能暂时拒绝超过 5 个并发的正确登录；中断预约随窗口到期释放。429 Retry-After 向上取整，关键 Redis 读写失败为 503。

代理信任边界是**不信任任何转发头**。Uvicorn 本机与容器均关闭 proxy_headers；伪造 X-Forwarded-For/X-Real-IP 无效。Compose 浏览器共享 Nginx 实际连接 IP 的登录配额，未实现代理后的逐客户端 IP 识别。Nginx 动态 DNS 和 Vite 配置未改。API 请求访问日志关闭，避免误放到查询串的凭据进入访问日志；不宣称公网部署或安全审计已通过。

```powershell
Push-Location backend
uv sync --frozen
uv run --frozen pytest tests/test_auth.py -q
uv run --frozen pytest -q
uv run --frozen alembic current
uv run --frozen alembic check
Pop-Location
```

认证测试使用真实临时 PG 与 `tm:test:p003_<随机值>:` Redis 专用空间，finally 只清本次的键。Redis ACL 故障仅作用于本次专用连接/用户；PG 撤销故障仅终止测试自己的连接。密码哈希资源异常有精确 Mock 补充，不能替代真实依赖证据。

完成安装、配置、PG/Redis 启动和迁移后，可运行以下真实 HTTP/Cookie 冒烟。脚本创建随机 FIXTURE 账户，验证改密/退出、恢复旧快照和 API 重启；finally 依据精确随机用户名、ID 和已知随机密码证明归属，再清理其会话及账户。不清空项目库，不重置共享 IP 配额，所以反复运行仍可能遇到正常 429；共享配额自然到期。

本机 API（8000 须空闲）：

```powershell
uv run --project backend --frozen python scripts/verify_auth_http.py --base-url http://localhost:8000 --origin http://localhost:5173 --start-local --evidence .local/auth-local.json
```

经 Vite（8000/5173 须空闲；test 环境与现有 Compose development 配额分开）：

```powershell
$env:APP_ENV = 'test'
uv run --project backend --frozen python scripts/verify_auth_http.py --base-url http://localhost:5173 --origin http://localhost:5173 --start-local --start-vite --evidence .local/auth-vite.json
Remove-Item Env:APP_ENV
```

完整 Compose（保留 PG/Redis/前端，实际重启 backend 两次）：

```powershell
docker compose --profile full build backend
docker compose --profile full up -d --no-deps --wait backend
uv run --project backend --frozen python scripts/verify_auth_http.py --base-url http://localhost:8080 --origin http://localhost:8080 --restart-compose --evidence .local/auth-compose.json
```

脚本失败退出非零，不打印 Cookie/CSRF/密码。本机脚本停止自己启动的 API/Vite，Compose 保留运行。脚本需本地项目 PG/Redis 管理连接，用于验收，不是产品账户清理接口或生产运维工具。

## 7. P0-04 偏好与个人历史

后端新增 GET `/api/me/memories`、PUT/DELETE `/api/me/memories/{key}`、POST/GET `/api/threads`、GET `/api/threads/{id}/messages`、GET `/api/trips`、GET `/api/trips/{id}`、GET `/api/trips/{id}/revisions` 和 GET `/api/trips/{id}/revisions/{revision}`。不开放 POST runs/messages、规划/体检/确认；前端没有新增页面。

写请求沿用 Origin、JSON、CSRF；POST threads 另需规范 UUID 的 Idempotency-Key。CORS 已允许 PUT/DELETE 和该请求头。所有私有数据响应 no-store。偏好 PUT 接收 `{value,scope:'GLOBAL',expected_version}`，四类 key 严格决定 value；删除在查询参数传 expected_version，并仍发送 JSON Content-Type。墓碑版本保留，GET versions 可见，重建使用该版本；重复删除不重复增版。

线程/行程/版本列表 limit 默认 20、上限 100，以 next_cursor 继续；消息将整数 next_cursor 作为下次 after_sequence。分页/投影及相同时间排序见 [07](07-P0实施规格与固定样例.md)。质量只读取保存报告，GET 不生成、体检或调用提供方。FIXTURE 样例显式标注，业务表不是供任意请求填入 Graph State 的入口。

```powershell
./scripts/setup-local.ps1
docker compose up -d --wait postgres redis
Push-Location backend
uv run --frozen pytest tests/test_business.py -q
uv run --frozen pytest -q
uv run --frozen alembic current
uv run --frozen alembic check
Pop-Location
```

完整认证及业务 HTTP 重启验收使用唯一临时数据库，真实注册/登录后，才通过受控仓储夹具填充自己的消息和行程。该写入不是产品 HTTP 生成/消息入口。以下两种方式**顺序执行**：

```powershell
uv run --project backend --frozen python scripts/verify_business_http.py --base-url http://localhost:8000 --origin http://localhost:5173 --start-local --evidence .local/business-local.json
docker compose --profile full build backend
docker compose --profile full up -d --no-deps --wait backend
uv run --project backend --frozen python scripts/verify_business_http.py --base-url http://localhost:8080 --origin http://localhost:8080 --compose --evidence .local/business-compose.json
```

本机 8000 须空闲，脚本不接管已有进程。Compose 模式会暂时将本项目 backend 指向临时库（test/FIXTURE）并实际重启；PG/Redis/前端和卷保留，结束后先恢复项目正常 Compose 配置，再 DROP 本次临时库。应在没有其他人同时操作该 backend 时复跑；不要与故障注入并行。脚本仅清本次用户/会话专用 Redis 键，**不删除共享登录 IP 限流键**。失败返回非零，证据不保存凭据。

本机临时进程结束后停止；Compose 正常服务继续运行。未改动冻结迁移，head 仍为 0003_run_result_source。重复读取及跨真实 API 重启的摘要/消息顺序/偏好和版本证据见 [P0-04 实施报告](implementation-reports/P0-04-实施报告.md)。

## 8. P0-05 纯领域核验

P0-05 R01/R02 已通过 [独立复审](reviews/P0-05-R01-R02-复审报告.md) 关闭，本节点已验收；原 [首轮审查](reviews/P0-05-代码审查报告.md) 保留历史发现。实际修复结果见 [修复报告](implementation-reports/P0-05-R01-R02-修复报告.md)。没有新增 HTTP 体检路由或业务写库；不需要模型/高德/Tavily Key。规则/事实/两轴口径见 [09](09-P0确定性规则内核.md)，实际命令和结果见 [实施报告](implementation-reports/P0-05-实施报告.md)。

以下根目录命令不需要 PG/Redis、不读取 .env；测试内另有禁止配置文件读取/socket 的隔离子进程证明：

```powershell
$env:PYTHONUTF8='1'
uv run --project backend --frozen pytest backend/tests/domain -q --confcutdir=backend/tests/domain
uv run --project backend --frozen python scripts/verify_domain_cases.py --evidence .local/p005-domain-cases.json
```

首轮实施记录为 121 项领域专项、320 项完整 backend pytest；本次修复为 171/370 项，完整套件仍需真实项目 PG/Redis。共享类型抽取后已重建 backend，并跑本机及 Compose 原 P0-04 HTTP 驱动，各 58 项及一次实际 API 重启，公开 Schema 一致。无前端改动，不据此声明业务页面验收。规则函数只接受显式参数，不因本机服务运行就获得数据库或网络能力。

机械修复返回独立快照、before_report/after_report、逐轮 changes 和 stop_reason，最多两轮；不能证明营业/时间安全、需要内容选择时停止。原始九场景仅为 FIXTURE 算法验证，P0-C09/C31 和原始业务场景状态不改。项目 head 仍为 0003，PG/Redis/前后端及数据卷保留；停止沿用第 2/3 节命令，不删除卷。

### R01/R02 修复复跑

本次只改事实解析/核验/修复，不改共享公开契约或 HTTP 接线。最终 171 项领域、370 项全套（含原 320）、九场景、迁移与健康通过。原本机/Compose 116 项 HTTP 重启为首轮历史，本次没有重跑浏览器、Vite 或完整 HTTP 重启矩阵。

```powershell
$env:PYTHONUTF8='1'
uv run --project backend --frozen python scripts/verify_domain_fixes.py --phase after --evidence .local/p005-fixes-behavior.json
uv run --project backend --frozen pytest backend/tests/domain -q --confcutdir=backend/tests/domain
```

47 组 FIXTURE 输入含明确矛盾/关闭/缺证据拒绝及乱序/输入不变性；额外 3 个测试验证模拟 REAL 标签下未知缺口保留及多条一致 CLOSED 的拒绝和来源稳定。原独立复现脚本退出 0 的含义是缺陷成功复现；修复后预期退出 1（旧缺陷断言失效），以新的正确行为回归为准。历史脚本/证据和 09 规则口径保留，不改为 CLOSED。

## 9. P0-06 工程待验收与提供方验证

已验收 P0-05 在 main 提交为 6340f0ffad0b76418d60228a555bbbaa9b28134d。本期工程经 [独立审查](reviews/P0-06-代码审查报告.md) 发现模型边界两项 P2 OPEN，仍待验收，已验收 6/23，P0-07 未开始；实际结果/限制见 [实施报告](implementation-reports/P0-06-实施报告.md)。当前 head 为 **0004_execution_usage**，旧 0001～0003 和原表/卷保留。此前章节的旧 head/测试数量是分期历史，当前完整回归 **439 项**，包含原 370 项；本期 69 项真实 HTTP 桩/执行层专项。

```powershell
# 根目录；不会调用外部服务或花费 API 额度
$env:PYTHONUTF8='1'
docker compose up -d --wait postgres redis
Push-Location backend
uv sync --frozen
uv run --frozen alembic upgrade head
uv run --frozen alembic current
uv run --frozen alembic check
uv run --frozen pytest tests/test_execution.py tests/test_providers.py -q --tb=short
uv run --frozen pytest -q --tb=short
Pop-Location
docker compose --profile full build backend
docker compose --profile full up -d --no-deps --wait backend
./scripts/verify-runtime.ps1 -BaseUrls @('http://localhost:18000','http://localhost:8080') -EvidencePath '.local/p006-health.json'
```

五项可选提供方配置只从本项目 .env/进程环境读取；Compose 仅注入 backend，缺 Key 不影响已有健康/认证/历史 API。不要把 Key 或完整 .env 发到聊天、报告或前端。HTTPX 0.28.1 已是生产依赖，不依赖开发环境偶然已有包。

真实验收脚本默认不运行，必须显式 --enable-live，且只使用先前已授权的小调用次数。此次 8+2 次已耗尽：`.local/p006-live-call-counts.json` 与 supplement 计数防止重跑自动发出额外请求，不删除它们来绕过额度。`--supplement` 只用于单独获授权的额外模型/Extract 验证，本次已执行，不能当普通回归命令重复运行。模型真实能力 FAIL，Web/高德覆盖 PARTIAL；修复网关权限并获新授权后才能补测，不自动切 FIXTURE 表示真实 PASS。

受控现场使用真实注册/登录和专属 Redis 命名空间、新建临时 PG 库，经内部仓储创建验收 run；不开放任何用户规划提交入口，也不声称完整任务取消/调度已集成。默认 pytest 仅用环回 HTTP 桩与本项目 PG/Redis，测试库逐个 finally 清理，只清专属键，保留共享登录 IP 配额、其他项目和数据卷。
