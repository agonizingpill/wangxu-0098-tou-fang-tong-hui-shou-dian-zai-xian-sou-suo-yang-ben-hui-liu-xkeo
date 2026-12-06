# 投放通 · 回收点在线搜索与样本回流

纱河片区再生网络的 7 人调度组维护回收点接收清单。过去每次开放时间和接收物变化都要重发一份表，查询服务降级时仍可能把居民引到停收点。复盘查找失败反馈时，运营从最新表调出的条件也会覆盖搜索当时使用的条件。

投放通用有效版本和现场开放窗口提供在线检索，在 Redis 故障或运营手动切换时使用复核清单。服务保存实际展示过的站点版本。运营对这份曝光登记反馈并可追记更正；异步样本任务使用曝光时的原始特征和指定截点的反馈。站点、调度名单和事件均为合成数据。

## 启动与权限

```sh
cp .env.example .env
docker compose up -d --build --wait
docker compose exec -T backend python -m scripts.seed_demo
curl http://localhost:18397/health
```

网关为 `http://localhost:18397`，后端直连为 `http://localhost:19397`，数据库端口为 `17897`。接口描述位于 `/openapi.json`。用 `POST /auth/login` 提交用户名、口令获取 JWT，业务请求带 `Authorization: Bearer <token>`。

| 账号 | 演示口令 | 操作 |
| --- | --- | --- |
| viewer | viewer-wangxu-demo | 查看有效版本、流量策略、曝光、反馈与离线样本 |
| operator | operator-wangxu-demo | 发起在线检索、记录及更正反馈、提交样本任务 |
| admin | admin-wangxu-demo | 运营权限、发布接收规则版本、切换检索策略、查看审计 |

## 调度剧本

1. 2026-12-06 10:00，运营从网格 (10,10) 咨询玻璃投放，发送 `POST /searches` 和 `{"event_at":"2026-12-06T10:00:00+08:00","material":"glass","grid_x":10,"grid_y":10,"max_results":2}`。
2. 主链路返回河埠分类角和运河再生亭，首次为 `cache_miss`。相同查询在 45 秒内可复用 Redis 缓存。使用 `GET /searches/{id}` 读取该次实际曝光及其版本。
3. 10:05 回访先记为未接收，经 `POST /searches/{id}/feedback` 提交 `point_code`、曝光中的 `revision_id`、`observed_at`、`outcome=declined` 和反馈说明。
4. 调度通知更换接收窗口，管理员在 `POST /points/RIVER/revisions` 发布 09:30 生效的补记。新查询可读到该版本，原曝光保留旧版。
5. 10:12 管理员在 `POST /serving-policy` 填写 `{"mode":"fallback","rationale":"切换预审玻璃回收站清单"}`。再次检索使用运河再生亭和环桥代收站，仍审查开放时间与接收条件。
6. 10:20 运营核对回访后把结果更正为 `accepted`。向同一反馈入口提交原曝光版本和原反馈 ID `supersedes`。反馈历史会留下两条记录。
7. 调度分别生成标签截点为 10:10 和 10:30 的样本。提交 `POST /sample-runs`，带 `starts_at`、`ends_at`、`label_cutoff`，由 `/jobs/{id}` 返回样本任务结果，之后读 `/sample-runs/{run_id}`。
8. 对照两批样本均使用曝光时 81 分的接收状态。只有晚一批采用更正后的反馈。

## 规则口径

- 查询按网格曼哈顿距离排序，距离相同按接收评分降序及编号升序。时段在 UTC+8 下按“含开启、不含关闭”判定。规则版本按查询事件时间筛选，距离超限、凭证关闭、物料不接收的点均不输出。
- 主链路缓存 45 秒。缓存键含精确事件时刻、查询参数和版本表世代计数。查询事务以一致快照选择版本。Redis 连接、读取或写入失败时进入同一复核清单，日志区分 `cache_failure` 和人工 `policy_override`。
- 允许在同一投放点追加生效时间不同的修订。已经记录的曝光与原版主键绑定。标签必须匹配实际呈现点、原版和反馈发生时间；更正须引用最新反馈。
- 训练窗口按搜索事件时间取左闭右开区间。标签事件不晚于截值，同一曝光选截值前最新一条。样本关联曝光版的物料、时刻和接待分，避免用后来补录的版本覆盖特征。窗口最大 31 天，标签基于 worker 计算时已录入的记录。
- 样本 JSON 支持 `limit` 与 `offset` 分页。演示没有训练模型和个人身份数据。

## 袋料问路排程

居民推着几袋不同物料在出发网格问路：横竖走一格算一分钟，到站即卸。`POST /route-plans`（语义别名 `POST /ask-routes`；operator/admin 可发起，任意登录角色可查）排出每站交哪几袋，每袋只派一次；到达时刻必须落在该站当时生效规则的开放窗口（UTC+8 含开不含关）且启用并接收该物料，才算开门收料。送不齐时 HTTP 仍为 201，结果里给 `missing_bags` 与 `missing_reasons`（`no_accepting_station` / `window_or_rule_unavailable`）。

请求体要点：

- `started_at`（或 `event_at`）加 `start:{"grid_x","grid_y"}`，或直接给顶层 `grid_x/grid_y`；时间为带时区 ISO 字符串。
- `bags:[{"id?","material"}]`，`id` 缺省取物料名；重复标识自动区分。
- `stations` 可内联规则：单版本用 `materials/opens/closes/active/intake_score/effective_at`，时序版本用 `revisions:[{effective_at,materials,opens,closes,active}]`，时刻取 `effective_at <= 到达时刻` 的最新版。`use_network:true`（或缺省 `stations`）时从 `drop_points`/`drop_revisions` 按 `started_at` 取生效版本快照，内联站点按 `code` 覆盖。
- `preference`：`distance`（默认，距离优先）或 `stops`（停站优先）。先最大化交付袋数，再在最高覆盖方案的 `(stops,total_distance)` Pareto 前沿上按声明顺序确定性选取；`pareto_frontier` 返回全部非支配路线。少走路且不多停、或少停且不多走的方案必被选中。
- `unloads:[{"bag_id","point_code","unloaded_at"}]` 录入实际卸货（含晚到记录）：已交袋全部扣掉，续排锚点取 `unloaded_at` 最大的实际最后卸货地点与时刻。
- `rule_updates:[站点规则]` 在途中追加新修订/新点位；规则更新使余程不再满足接收条件时，用更新后的规则表与全部卸货记录重算（纯引擎 `remaining_plan_still_valid` 可先判失效，`RouteSession` 封装会话式 `record_unload/update_rules/replan`）。

状态化工作流（结果写入 `route_plans`/`route_unloads`，迁移 `013_route_plans.sql`）：

1. `POST /route-plans` 计算并保存请求快照与结果，返回体即排程 JSON 并带 `id`。
2. `POST /route-plans/{id}/unloads` 追记实际卸货；同一计划同一袋唯一（冲突按袋更正落点与时刻）。
3. `POST /route-plans/{id}/replan` 合并库内全部卸货记录与本次 `rule_updates` 重算，新单以 `parent_id` 链接原单。
4. `GET /route-plans/{id}` 读请求快照、结果与卸货记录；不存在返回 404，输入非法返回 422。

演示剧本（与首页调度同刻同起点，使用种子网络四袋）：

```sh
curl -s localhost:18397/route-plans -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{
  "started_at":"2026-12-06T10:00:00+08:00","grid_x":10,"grid_y":10,"use_network":true,
  "bags":[{"id":"g","material":"glass"},{"id":"p","material":"paper"},
          {"id":"f","material":"fabric"},{"id":"m","material":"metal"}]}'
# 推荐：DEPOT(纸,10:01,1格) → CANAL(玻璃+织物,10:04,共4格) → RING(金属,10:09,共9格)
# stops_count=3 total_distance=9 missing_bags=[]；Pareto 前沿另含 RIVER→CANAL→RING 同指标路线
```

纯计算引擎在 `backend/domain/route_planner.py`（仅标准库，`plan_route(payload_dict)` 或 `plan_route(start,bags,stations,started_at=...)`，别名 `plan_routes/plan_delivery/ask_route/replan_route`；兼容模块 `domain/bag_routing.py`、`domain/route_planning.py` 与 `backend/route_planner.py`、仓库根 `route_planner.py`），场景与 200 组随机穷举交叉校验在 `backend/tests/test_route_planner.py`，HTTP 处理测试在 `backend/tests/test_route_planner_api.py`（`pytest` 共 224 项）。

## 技术与运维

| 模块 | 实现 |
| --- | --- |
| Web、JWT 和错误处理 | Python 3.11.2、FastAPI，`backend/main.py` 与 `backend/core/` |
| 策略、开放窗口和曝光 | `backend/domain/serving.py`、`route_cache.py`、`policies.py`，PostgreSQL 快照及 Redis |
| 袋料问路排程 | `backend/domain/route_planner.py`（纯引擎）、`route_planner_routes.py`、`route_planner_store.py`，`013_route_plans.sql` |
| 反馈和特征 | `backend/domain/feedback.py`、`samples.py`，业务 SQL 位于 `backend/migrations/` |
| 网关 | Nginx 转发 API |

枚举 `Material`、`Route`、`Outcome` 在 `backend/domain/contracts.py` 维护，迁移 `010_collection_network.sql`、`011_exposure_history.sql`、`012_learning_samples.sql`、`013_route_plans.sql` 提供持久化限制。五个容器均可用 `docker compose ps` 查看，排查时用 `docker compose logs backend worker`。本地开发从 `backend/` 装载 `requirements.txt` 后用 `uvicorn main:app --reload`，提供 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET`。Compose 端口通过 `GATEWAY_PORT`、`BACKEND_PORT`、`DB_PORT` 配置，`SEED_DEMO` 控制自动导入。共享环境应更换演示口令和密钥。用 `docker compose down -v` 清理本地演示。

MIT 许可。详见 [LICENSE](LICENSE)。

## 目录结构

```text
├── backend/                 FastAPI 应用、业务处理和后台任务
│   ├── main.py              应用入口，注册 API 路由并在启动时执行数据库迁移
│   ├── Dockerfile           构建 API 和 worker 共用的 Python 镜像
│   ├── requirements.txt     Python 依赖清单
│   ├── core/                运行配置、权限、数据库、审计与任务队列
│   │   ├── config.py        读取数据库、Redis 和应用运行配置
│   │   ├── auth_routes.py   登录和身份查询接口
│   │   ├── jobs.py          后台任务入队与状态查询
│   │   └── queue_worker.py  从 PostgreSQL 取任务，执行后记录结果并更新 Redis 心跳
│   ├── domain/              回收站点版本、在线查询与降级、曝光反馈、训练样本与袋料排程
│   │   ├── routes.py        业务 API 的路由入口
│   │   ├── route_cache.py   管理 Redis 的站点查询缓存
│   │   ├── serving.py       按版本与开放时段提供查询、降级和曝光记录
│   │   ├── route_planner.py 多袋网格问路的纯函数排程引擎（Pareto 选路、续排重算）
│   │   ├── route_planner_routes.py / route_planner_store.py 问路 HTTP 接口与排程持久化
│   │   ├── feedback.py      保存与曝光关联的反馈和更正
│   │   ├── samples.py       根据曝光原特征与反馈截点生成训练样本
│   │   ├── tasks.py         为 worker 注册本项目的异步任务
│   │   └── seed.py          准备业务演示数据
│   ├── tests/               排程引擎场景/穷举校验与 HTTP 处理测试（pytest）
│   ├── migrations/          按编号执行的 PostgreSQL 迁移，覆盖回收网络、曝光历史、学习样本与排程单
│   │   └── 001_core.sql     创建账号、审计事件和任务队列表
│   └── scripts/             演示环境初始化命令
│       └── seed_demo.py     初始化演示账号并导入业务样例
├── gateway/                 Nginx 网关配置
│   └── default.conf         转发 HTTP 请求到 API，并限制登录频率
├── .env.example             本地启动所需的环境变量示例
└── docker-compose.yml       编排网关、API、worker、PostgreSQL 与 Redis
```
