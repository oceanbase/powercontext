---
title: 参考监控环境
description: 按需启动 metrics、traces 和结构化 logs 存储，自动配置 dashboard 和告警。
---

# 参考监控环境

需要在本机存储并查询 Metrics、Traces 与结构化 Logs 时，可使用[参考监控部署](https://github.com/oceanbase/powercontext/tree/master/deploy/observability)。

普通单机开发与嵌入式 SDK 无需启动该环境；已有团队监控基础设施时，可通过 `connect` 子命令直接接入外部平台。

| 组件 | 职责 |
| --- | --- |
| Prometheus | 存储 Metrics |
| Tempo / 本地 Phoenix | 存储与查看 Traces |
| Loki | 存储精简结构化 Logs |
| Grafana | 自动配置数据源与看板 |
| OpenTelemetry Collector | 通过 OTLP/HTTP 接收并转发遥测信号 |

## 接入已有监控平台

若已部署 Prometheus、OTel Collector、Tempo、Loki 与 Grafana，无需安装 Docker 或执行 `up`，运行 `connect` 生成本地接入文件（仅生成配置文件，不修改远端配置或启停服务）：

```bash
powercontext observability connect \
  --otlp-endpoint http://existing-collector:4318 \
  --server-env /path/to/existing.env \
  --metrics-target powercontext.example.internal:8000 \
  --prometheus-url https://monitoring.example/prometheus \
  --tempo-url https://monitoring.example/tempo \
  --loki-url https://monitoring.example/loki
```

### 参数与凭据管理

- `--otlp-endpoint` 填写 OTLP/HTTP 基础地址（不可填写 gRPC 端口或追加 `/v1/traces`），须从 Server 所在网络可达；查询 URL 须从运行 CLI 的机器可达（支持反向代理子路径；启用 TLS 时校验证书，私有 CA 须加入对应信任库）。
- 可通过 `POWERCONTEXT_OBSERVABILITY_HOME` 指定独立配置目录（同一目录不可混存 `managed` 与 `external` 配置，且不会覆盖已有部署；不带参数重复运行 `connect` 可查看当前连接，修改请直接编辑配置或更换目录）。
- 认证头通过 JSON 文件传入（如 `{"Authorization":"Bearer ...","X-Scope-OrgID":"tenant"}`）：`--otlp-headers-file` 用于导出端，查询端分别使用 `--prometheus-headers-file`、`--tempo-headers-file` 与 `--loki-headers-file`（互不复用；切勿将凭据写入 URL 或命令行参数）。

### 接入步骤

命令输出的配置目录下 `external/README.md` 列出了完整操作：

1. **Prometheus**：将 `prometheus-scrape.yaml` 合并入现有抓取配置；若 Server 开启鉴权，将生成的 `observe-token` 只读挂载给 Prometheus 并配置适当文件权限。
2. **Grafana**：通过 Grafana Import 导入 `external/dashboards/` 下的 JSON 并绑定现有数据源（不要求固定 UID，按说明开启 exemplar 与 trace-to-logs 关联）。
3. **Collector**：在 logs pipeline 中启用 `otlp` receiver 并接入生成的字段白名单 transform（Server 直接通过 OTLP/HTTP 发送精简字段；若同时指定 `--log-directory` 生成本地审计 JSON，切勿再用 filelog 重复采集同一份文件）。
4. **重启 Server**：停止原 Server 后保留原业务配置，以 `powercontext server run --env-file /path/to/existing.env --observability` 重启（原生个人服务安装时加 `--observability`，Docker 部署额外加载生成的 `server.env`）。
5. **告警规则**：按需审阅并导入 `external/alerts.yaml`（Collector 片段不覆盖原有 receiver/exporter/路由；规则不含参考监控栈自监控告警）。

验证接入状态（`up`/`down` 不控制 `external` 接入的外部组件）：

```bash
powercontext observability status
powercontext observability check
powercontext observability check --exercise
```

- `status` 显示已保存配置；`check` 查询已配置的后端而不发送业务请求（缺少查询地址显示 `NOT VERIFIED`，最近 15 分钟无数据显示 `IDLE OR NOT DELIVERED`）。
- `--exercise` 要求三个查询地址齐全，会发送一条明确采样的只读 capabilities 请求并在 60 秒内等待同一 trace ID 的 trace、日志与 metric exemplar（要求 Prometheus 开启 OpenMetrics 抓取与 exemplar 存储）。

## 使用 CLI 一键托管参考监控栈

确保环境中已安装含 `cli`、`server` 与 `tracing-otlp` 的 PowerContext 以及正在运行的 Docker Engine 与 Docker Compose：

```bash
powercontext observability up --server-env /path/to/existing.env
powercontext server run --env-file /path/to/existing.env --observability
powercontext observability check --exercise
```

- **配置合并与冲突校验**：`up` 只读取现有 `.env` 的监听地址、端口与 Bearer Token，不修改原文件也不启动业务 Server。先正常停止旧 Server 再带 `--observability` 重启。若环境变量中存在显式冲突的 `OTEL_EXPORTER_OTLP_{TRACES,LOGS}_{ENDPOINT,HEADERS,TIMEOUT}` 或 `OTEL_SDK_DISABLED`，`--observability` 会报错拒绝启动（如需保留自定义配置，请手动导出遥测变量并省略该标志）。
- **无环境文件与后端选择**：无 `.env` 时可直接执行 `observability up` 和 `server run --observability`（非默认地址首次通过 `up --server-url` 指定）。`--backend` 当前仅支持默认值 `docker-compose`。
- **目录与输出**：配置默认保存在用户数据目录 `powercontext/observability`（可通过 `POWERCONTEXT_OBSERVABILITY_HOME` 覆盖，不随 `POWERCONTEXT_HOME` 变化）。首次 `up` 输出配置文件目录、Grafana/Phoenix 地址、Grafana 密码文件路径（密码不打印到终端）以及 `server.env`（Docker 模式为 `container.env`）和重启命令；重复运行 `up` 不覆盖已有凭据或地址。自定义启动脚本可先导出 `server.env` 再运行原命令。

### 本地 Phoenix、网络与各部署模式适配

- **本地 Phoenix**：同一 Compose 栈内置 Phoenix（端口 `6006`，首次可通过 `--phoenix-port` 修改），数据持久化在独立命名卷（仅绑定环回端口）。Collector 内置 `otlphttp/phoenix` exporter 同时将 Trace 发往 Tempo 与 Phoenix，不记录 prompt 或响应正文。`up` 不阻塞等待 Phoenix 镜像拉取就绪（完整监控栈建议给 Docker 分配约 4 GiB 内存，Phoenix 镜像约 1.5 GB、运行时约 0.5–1 GiB）；`down` 停止容器但保留数据卷。
- **Docker 到宿主机的网络**：Prometheus 默认通过 `host.docker.internal` 抓取宿主机 Server。在原生 Linux 上，容器无法直接访问仅监听 `127.0.0.1` 的宿主机进程：需为 Server 配置 Docker 可达的监听地址与 `--metrics-target host:port`、开启鉴权并设置宿主机防火墙（或改用 Docker 模式部署；原生个人服务固定要求环回监听）。`up` 完成后执行 `check` 核对数据抓取。
- **原生个人服务**：在 `service install` 时传入 `--observability` 保存开关（沿用权限与身份校验；原已停止的服务需手动 `service start`）：

  ```bash
  powercontext service install --env-file /path/to/existing.env --observability
  powercontext service status
  ```

- **已有 Docker 服务**：确保业务镜像基于包含 OTLP exporter 的正式 `docker/Dockerfile` 构建，将生成的 `server.compose.yaml` 与业务 Compose 合并以注入遥测 env、专用日志卷及监控网络（不覆盖业务数据库与镜像）：

  ```bash
  powercontext observability up --server-mode docker \
    --server-env /path/to/existing.env --server-url http://127.0.0.1:8000

  docker compose -f /path/to/business.yaml -f /absolute/observability/server.compose.yaml \
    up -d --no-deps powercontext
  powercontext observability check --exercise
  ```

  - 默认假设业务服务名为 `powercontext`（UID/GID `10001:10001`）；若不同，首次初始化传入 `--metrics-target actual-service-name:8000`、`--server-uid` 与 `--server-gid`。专用日志卷由一次性初始化容器设置权限并由 Collector 只读挂载（不接触业务数据库卷）。若业务 Compose 中存在显式 `environment` 变量会覆盖附加 `env_file`，请预先清理冲突项。
  - 拆分 API/background 部署可在首次 `up` 时加 `--background-target background-service:8001`，并为 background 服务挂载相同日志卷与网络（不支持 Kubernetes 自动安装）。

### 状态查看、排障与日志导出

```bash
powercontext observability status
powercontext observability check
powercontext observability down
```

- `down` 仅停止参考监控栈容器，不停止业务 Server，也不删除 volume、配置或密码。并发操作冲突由 `operation.lock` 拦截（确认无进程运行后可手动清理残留锁）；端口冲突可在首次初始化时用 `--grafana-port`、`--gateway-port` 调整。模板版本升级不兼容时请使用对应版本处理现有配置。
- **OTLP 日志与本地审计文件**：启用 `POWERCONTEXT_SERVER_LOGGING_OTLP_ENABLED=true` 后，Server 直接通过 OTLP/HTTP 发送白名单允许的结构化日志并保留控制台输出（队列满或 Collector 不可达不影响业务）。可选 JSON 文件按进程独立存放（单文件 10 MiB、保留 3 个备份、启动时清理至最多 64 组共约 2.5 GiB 名义上限，非严格磁盘配额），Collector 不读取该文件，而是由 OTLP 字段白名单统一裁剪自由文本 message、异常栈与路径。

## 从源码启动（开发验证）

在安装有 Docker Compose、OpenSSL 与 `uv` 的仓库根目录执行：

```bash
uv run --locked python deploy/observability/init.py
docker compose -f deploy/observability/compose.yaml up -d
uv run --locked --extra tracing-otlp python deploy/observability/run-host.py
```

- **开发主机行为**：`run-host.py` 在前台以独立数据库监听 `18080` 端口并启用认证（清空继承的业务与模型配置，不调用付费模型，注意防火墙限制）。
- **Grafana 登录**：访问 <http://127.0.0.1:13000>，用户名 `admin`，密码保存在 `deploy/observability/.local/grafana-password`。

在另一终端运行端到端查询校验（发送采样请求并从 Prometheus、Tempo、Loki 查询实际落盘数据）：

```bash
uv run --locked --extra tracing-otlp python deploy/observability/verify.py
```

## 监控口径与读数说明

部署目录的 `README.md`、`RUNBOOKS.md` 与 `ACCEPTANCE.md` 记录了容器拓扑、保留期、队列/重试预算与告警处置指南。

- **拆分部署**：API/background 拆分部署需使用 OceanBase 并分别配置抓取目标（background 仅开放独立端口提供 metrics/liveness）；Server 启动不依赖监控后端先行就绪。

- **看板分工与缺失口径**：Service 看板展示请求、延迟与结果；Processing 展示本地待处理观察、确认完成、策略阻止与 worker 状态；Dependencies 展示缓存依赖探针、采集链路与告警。缺失或过期数据均显示未知，usage 观测仅作运行时参考，不作为计费依据，`pending` 等待时间代表本地观察起始时长，不等同于持久化积压总时长。
- **关联查询与隐私过滤**：支持按 Trace ID 从日志跳转 Tempo 查询（仅 sampled context 在 OpenMetrics 输出 exemplar，查询为空可能由未采样、投递失败或保留期过期引起）。Collector 写入 Loki 前删除自由文本 message 与 traceback，仅保留白名单字段。
- **告警与边界**：内置告警覆盖目标不可达、依赖异常、持续错误、任务长期无进展、信号缺失与采集失败（no-op 与策略 hold 不计为故障），外部通知通道需自行接入。参考栈使用单节点本地存储且仅监听环回，投入生产前须在入口配置 TLS 并评估备份与容量。

## Scope 与业务看板

默认首页为**全服务总览**（每 15 秒刷新，读取 Prometheus 与规则状态，首屏不扫描 Scope 库存）。先筛选服务角色与实例，再依次查看当前异常、观测新鲜度、依赖状态、请求趋势与后台进展：

| 看板 | 筛选参数 | 默认展示 |
| --- | --- | --- |
| 全服务总览 | 服务角色、实例 | 当前异常与处理入口、就绪、抓取时间、依赖、请求、执行失败、延迟和积压 |
| Scope 业务进展 | Scope ID、UTC 用量周期 | 当前处理状态、失败执行证据、产物、候选和反馈 |
| 后台处理 | 服务角色、实例、处理类型 | 执行/排队/并发上限、结果待确认、结果、耗时及按处理类型进入的日志 |
| 模型调用 | 服务角色、实例、Provider、协议能力、执行进程 | 调用次数、结果比例、P50/P95、父进程/Worker、HTTP 状态和逐次日志 |
| 服务与采集 | 服务角色、实例、操作、处理类型、错误分类 | 请求结果、状态码、依赖、采集状态与筛选后的诊断日志 |

五个主看板位于 `PowerContext` 文件夹，原库存与用量（`pc-business`）、Scope 活动（`pc-scopes`）与依赖明细（`pc-dependencies`）保留在 `PowerContext 高级明细`（原 URL 兼容）。Scope 快照采用手动刷新，避免定时扫描业务库存。

### 看板交互与异常排查

- **就绪、抓取与异常列表**：就绪超过 120 秒未更新、抓取超过 45 秒或不可达时显示未知（抓取失败可能源于进程、网络或观测凭据）。当前异常通过 `pc-alerts` Infinity 数据源查询 `/api/v1/alerts`，区分 `pending` 与 `firing`；导出失败率图展示实时速率，无流量时不计入测得失败率。
- **下钻日志与实例关联**：点击曲线数据点固定提示框后选择“查看此时的相关日志”，可打开该时间点前后 5 分钟的诊断日志并保留筛选标签（模型表按实例与当前范围跳转，通过 `service_owner_role` 包含对应 Worker；精确实例关联要求 `service_target` 与 Prometheus `instance` 一致，未标记目标的旧日志仅在“全部实例”下可见，字段定义见[身份与关联约定](observability.md#operational-fields-与关联)）。服务诊断页默认暂停自动刷新（可通过右上角开启，带 `refresh=15s` 的链接保持自动刷新）。
- **典型告警下钻**：
  - *请求持续失败*：按操作与 HTTP 状态码展示最近 5 分钟失败数并跳转对应日志（`401` 表示认证被拒，`403`、参数错误与 `5xx` 分开排查；MCP 失败不虚构 HTTP 状态码）。
  - *后台处理停滞*：打开同实例/同 family 最近 24 小时至多 30 天的阻塞证据；`window_attempt_limit` 说明停止重试原因，具体报错请看日志（`activeAt` 为规则开始满足条件时间）。
  - *日志最近记录*：展示最近 24 小时最新事件时间（有流量无新日志时检查采集链路，旧进程须正常重启才能加载 OTLP 日志直传配置；勿反复重启 Collector 触发容器挂载文件重复补采）。
- **Provider 与状态码边界**：服务页 HTTP 状态码排除健康检查、metrics 与 MCP bridge，反映对外 REST 状态而非上游 Provider 状态（流式响应可能保留 HTTP 200 同时执行失败，详见[响应计数约定](observability.md)）。开启 Provider 观测需重启加载新 Server 代码、更新 `pc-providers.json` 并向 Collector 白名单合并 `provider`、`model_capability`、`provider_retry`、`provider_error_code`（详细字段见[Provider 观测约定](observability.md#provider-调用观测)）。
- **Business 统计与 Scope 活动**：
  - 在 **Business** 输入 Scope ID 后点击 **Refresh** 获取快照：`as_of` 为当前库存时间，`today`/`7d`/`30d` 为 UTC 用量周期（独立于 Grafana 时间范围）。Memory 计数统计当前 `atomic` Memory head（失效含 `forgotten`/`merged`/`retired`），供应商未返回的 Token 保持 `null`。内部统计适配器以原 Server 身份调用 `POST /v1/stats`（5 秒超时、8 并发、16 MiB 响应上限，不缓存、不对外开放端口），所有 Grafana 读者共享该统计身份，仅向可信运维开放。
  - **活动与证据明细**（`pc-scopes`）基于开启 INFO 日志后的结构化日志计算 `application.scope.completed`（不把 Scope ID 写入 Prometheus 标签；多 Scope 请求计多次参与而全局请求数只加一次；派发前拒绝对齐 Service 面板）。Runtime 与子进程 span 继承 `scope`、`powercontext.scope.id` / `powercontext.scope.ids`；**Background** 角色含子进程 `worker` 事件，**Combined** 选 `all`，CPU/RSS 等共享资源保持全局展示。

### 升级已有部署

- **备份与合并**：升级前先备份手工修改的配置文件，再合并看板 JSON、数据源与 Collector 白名单中的 `service_target`/`service_owner_role`（日志接收器同时支持根目录与一层子目录 JSONL；更新不会覆盖已保存的托管配置）。
- **重启与凭据**：按需受控重启 Grafana 与受影响组件，避免频繁调用热重载接口。外部导入生成的 `alerts-datasource.yaml` 需将 Prometheus URL 调整为 Grafana 可达地址并保护其查询凭据。

## Scope 详情看板

打开 **Scope 业务进展** 选择 Scope 并刷新，页首 **Scope · 服务流程 · 当前快照** Canvas 会串联输入库存、调度执行、候选审核、产物库存、检索与生命周期维护。

点击节点可带入 Scope 与时间范围下钻明细（缺失观察显示灰态）；下方表格按失败与策略阻止优先排序（库存/任务为当前快照，趋势图随 Grafana 时间范围）。

- **全家族拓扑覆盖**：涵盖 Memory、Topic Memory、Profile、Experience、Skill、Handoff、Prompt 七类后台处理（Coding Agent 单列在 Client 分组）。Source 调度按配置连接前四类，后三类由显式 Dream 触发（Prompt 另有直接配置写入路径，且新增 Source 不自动生成 Prompt）。并列展示产物与待审数；Handoff 仅计入 committed 记录，Prompt 库存为持久化配置数；连线反映处理关系，无宿主回执时采纳情况保持未知。
- **检索与读取统计**：四类可检索产物展示各自直接检索 p95（上下文准备计入下方整体指标不按 Family 分摊；Profile 统计含 `304` 的 head/revision 读取；Handoff 统计 `continue_handoff` 成功 p95，Prompt 统计 `get_prompt_configuration` 成功 p95）。Scope 日志 `artifact.read.completed` 按 Family 细分内容返回、`304`、失败与取消。
- **`include_processing` 调度诊断**：`POST /v1/stats` 传入 `include_processing: true` 后，返回每 Scope 的处理绑定、持久化代数及本地调度观察（`acknowledged` 表示持久化确认，等待起点为本地下界，远端未观察到的拆分子节点显示未观察）。处理节点附带当前本地重试周期的 `last_error_code`（有限错误类别，不含异常正文）、`last_error_stage`（调度观测边界）与 `last_error_at`（UTC 时间），直至确认完成后清除（重启或缓存淘汰会清除该临时观察；旧 Server 缺少字段时显示未接入）。
- **检索指标与故障下钻**：检索指标覆盖 Memory、Atomic Memory、Topic Memory、通用 Artifact 搜索、上下文准备及带查询的 Skill library 请求（空结果计成功，无查询浏览不计入；缺少标注或宿主回执时相关性与采纳率保持未知；Experience 结果为累计观测，Skill 反馈次数不做去重）。升级该看板时需重启 Server 加载新代码、更新 `pc-flow.json` 与统计代理脚本，并将 `retrieval_family`、`retrieval_outcome`、`result_count`、`read_outcome` 合并入 Collector 白名单（本功能不开启自动遗忘或删除策略）。点击失败执行固定链接（关联原 worker 身份及失败前后 5 分钟）跳转对应日志与 trace 后，需同步核对调度确认代数、产物库存与新事件以确认恢复。
