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
- 升级 PowerContext 软件包会保留已有托管部署的配置。要升级 Grafana，先备份部署目录中的 `compose.yaml` 和 Grafana 数据卷，再从新版软件包的 `powercontext/observability/resources/compose.yaml` 中复制 `services.grafana.image` 的完整值（含版本标签和 SHA256 摘要），仅替换部署目录中 `compose.yaml` 的这一项。运行 `powercontext observability up`，在 CLI 输出的 Grafana 地址后加上 `/api/health` 核对版本。
- **OTLP 日志与本地审计文件**：启用 `POWERCONTEXT_SERVER_LOGGING_OTLP_ENABLED=true` 后，Server 直接通过 OTLP/HTTP 发送白名单允许的结构化日志并保留控制台输出（队列满或 Collector 不可达不影响业务）。可选 JSON 文件按进程独立存放（单文件 10 MiB、保留 3 个备份、启动时清理至最多 64 组共约 2.5 GiB 名义上限，非严格磁盘配额），Collector 不读取该文件，而是由 OTLP 字段白名单统一裁剪自由文本 message、异常栈与路径。

## 观测已有的模型网关

用 Prometheus 容器能够访问的网关地址启动同一套参考栈。沿用原有的 Server 和网关配置。参考栈会启动监控容器，并写出私有的 `model-gateway.env`，供网关连接 OTLP 接收端。

```bash
powercontext observability up --server-env /path/to/existing.env \
  --model-gateway-target host.docker.internal:8787
powercontext server run --env-file /path/to/existing.env --observability
```

在不同终端分别启动 Server 和网关。启动或重启网关前，从 `up` 打印的部署目录加载 `model-gateway.env`：

```bash
set -a
. /path/to/observability/model-gateway.env
set +a
pc-gateway
```

- **网络与认证**：Docker 必须能访问网关的 HTTP 监听地址。在 Linux 上经宿主机路由时，为 `PC_GATEWAY_LISTEN` 选择合适的绑定，并用宿主机防火墙限制访问。模型监听地址不是回环地址时需要 `PC_GATEWAY_API_KEY`。网关抓取端点无需认证。
- **同一容器网络**：网关与监控服务在同一容器网络时，用容器名和端口作为抓取目标。使用 Compose 遥测代理时，在该容器中设置 `OTEL_EXPORTER_OTLP_ENDPOINT=http://gateway:8080`。

通过网关发送一次普通的 Chat Completions 或 Responses 请求，等抓取完成后再检查：

```bash
powercontext observability check --exercise
```

- **检查范围**：确认网关抓取当前可用、仪表盘使用的指标族可以查询，且被抓取的网关进程至少完成了一次模型调用。少见结果的计数可以为零。这次演练只主动发送一个只读的 Server 请求，网关模型流量需要另外发送。
- **打开调用**：在 Grafana 打开 **PowerContext · Model Gateway**（`pc-gateway`）。在 **View** 中选择 **Gateway lifecycle**，再点 **Gateway call duration** 上的 exemplar，即可在 Tempo 中打开该采样调用。
- **证据日志**：生成的配置会启用 Gateway OTLP 证据日志。打开 `up` 或 `status` 打印的 Gateway 日志 URL，或在 Grafana Explore 中选择 Loki，查询 `{service_name="powercontext-gateway"} | json`。Gateway 根 span 的 **Logs for this span** 打开对应的证据日志；带采样 trace ID 的 Loki 日志可以跳回 Tempo。宿主机和容器中的 Gateway 都可以走这条链路，前提是能访问带认证的 OTLP 接收端。日志保留完整的证据 JSON。字段见[证据契约](gateway-evidence.md)。
- **接到已有部署**：同一个 Collector 也可以把网关 trace 发给 Phoenix。单位、标签和采样见[网关遥测](observability.md#gateway-telemetry)。给已有托管部署加网关监控并保留原配置时，另设 `POWERCONTEXT_OBSERVABILITY_HOME`，并选用空闲的监控端口。

### 查看 Gateway 召回改写

设置 `PC_GATEWAY_CONTEXT_DISAMBIGUATION=on`，配置 Gateway 抓取目标，然后打开 **PowerContext · Gateway Recall**（`pc-gateway-recall`）。

- **Initial recall paths**：按首次路径统计符合条件的外部用户回合，每轮计一次。原文包含回退；复用可以沿用此前的跳过结果。
- **Prepare after a changed query**：按已记录的 Core 结果统计。同一轮刷新可能再增加一次结果。没有复用绑定也计为空。
- **读数**：次数由 Prometheus 估算，分母为零时留空。配置卡片显示所选时间范围结束时的配置。Gateway 配置采集不完整或没有抓取目标时，显示 Unknown。

在 **Searchable requests** 里按 Session、首次路径或任一次 prepare 结果筛选已采样的 Gateway trace：

- Session 筛选作用于请求明细。设置 `PC_GATEWAY_SESSION_EVIDENCE=on` 可得到进程内指纹。Session 选择全部时，可以看到未绑定指纹的请求。
- Trace 按顺序展示准备结果、发送前检查和传输交接。携带上下文的交接表示 Gateway 已把该请求交给传输层；发送结果记录是否观测到完整上游响应。
- 采样和导出是否可用会影响明细覆盖率。打开 trace 详情需要 Grafana Explore 权限。

展开 **Recall diagnostics** 查看上游尝试、辅助调用延迟、缓存复用和上报覆盖率。这些面板描述运行时的处理过程。按标注核对相关性时，使用[合成样本召回评估](https://github.com/oceanbase/powercontext/tree/master/tests/e2e/gateway_recall)。运行遥测不包含查询和召回正文。

### 查看与对比 Gateway Session

启动 Gateway 时加载生成的遥测环境，并设置 `PC_GATEWAY_SESSION_EVIDENCE=on`。同一宿主会话和 Scope 在同一 Gateway 进程内使用相同指纹。重启或换一个实例后，指纹可能变化。

打开 **PowerContext · Model Gateway**（`pc-gateway`），先设置 Grafana 时间范围：

1. **Global** 显示 Gateway 汇总指标。
2. 查找会话时，在 **View** 中选择 **Find a fingerprint**，再点 **Recent observed fingerprints** 表中的指纹。链接会保留时间范围并打开该指纹的 **Session** 视图。
3. 已有指纹时，在 **View** 中选择 **Session**，把指纹粘贴到 **Session fingerprint**。
4. 也可以在 Loki Explore 中查找指纹：

```text
{service_name="powercontext-gateway"} | json session="evidence.session_fingerprint" | session!=""
```

用第二个浏览器标签打开同一仪表盘，即可对比另一个 Session 或时间段。每个标签页各自保留指纹和时间选择。在 **Attempt details** 表中选择 trace ID，即可在 Tempo 中打开采样调用。

- **总量**：全局总量由 Prometheus 根据抓取样本估算计数器增量。Session 总量统计匹配的 Loki 证据。一次尝试和它所属的调用可以落在不同时间范围。
- **阶段**：两个视图都区分传输交接、重试、收到 HTTP 响应头和发送前拦截。**Upstream HTTP status** 把 HTTP 429 和其他 4xx 分开显示。
- 在 **Attempt details** 中，**Transport** 显示 HTTP、WS full（全量）或 WS delta（增量）。**Stage** 显示最后观测到的阶段，**Detail** 显示故障或回退 HTTP 的原因。**Write done** 记录本地 WebSocket 写入完成时间，写完不能证明模型已经收到请求。
- 请求大小按交给传输层的 HTTP 正文或序列化后的 WebSocket 消息计量，不含头部和帧开销。**First chunk** 可以是 HTTP 正文块或转换后的 WebSocket 事件。全局延迟图显示分位数，完成时间仅统计 HTTP 正文。Session 图还显示 WebSocket 事件流完成时间，每张图或表最多显示 1,000 条记录。

请求缓存命中率用缓存读取大于零的响应数，除以缓存读取已知的响应数。输入复用率在输入和缓存读取都已知的响应中，用缓存读取 Token 总和除以输入 Token 总和。比较比率时，同时看 **Cache observations in range** 和 **Input reuse sample in range**。

- 标记为 `missing_terminal` 的流不参与缓存比率计算。Token 总量和覆盖统计包含完整响应，以及至少报告过一项计数的中断尝试。明确报告的零仍显示为零。
- 某个 Token 方向没有报告值，或比率没有可用分母时，不显示数值。

两张 Token 趋势图的单位都是 Token 每秒：

| 视图 | 计算方式 |
| --- | --- |
| 全局 | 使用 Grafana 的 Prometheus rate interval，可能包含选定范围开始前的抓取样本 |
| Session | 按图表间隔回看，最短一秒，只用所选范围内的证据。速率等于观测数量除以图表间隔的秒数 |

如果最后一个分桶的结束时间超出所选范围，Grafana 可能裁掉最后一个点。Session 区间汇总和逐次表仍包含匹配的记录。

选择 **Telemetry** 可检查 Gateway、Collector 和 Loki 的抓取状态、Gateway stdout 证据丢失、OTLP 队列和导出结果，以及 Collector 到 Loki 的导出失败。这些信号覆盖整个部署。证据未启用、导出丢失、Loki 不可用或保留期结束，都可能让 Session 记录缺失。OTLP 成功表示接收端返回 HTTP 2xx。要确认实际存进了后端，再查询 Loki 或 Tempo。字段、采样和隐私边界见 [Gateway 证据](gateway-evidence.md)。

软件包升级会保留已有部署文件。先备份自定义仪表盘，再用新版软件包里的同名文件替换部署中的 `grafana/dashboards/main/pc-gateway.json`，并保留 UID 和链接。如果旧的 `pc-gateway-session.json` 是上一版软件包中未经修改的副本，把它移到 Grafana provisioning 目录以外备份。自定义仪表盘和存储卷留在原地。Grafana 会从 provisioning 目录重新加载仪表盘。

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
- 调用 `POST /v1/stats` 时设置 `include_processing: true`（默认关闭），每个 `by_scope` 项会返回加工绑定和持久化的请求、处理、脏数据及清理代数。完成确认不能单独证明已生成制品。所有运行后台加工的节点都从加工 intent 和 Source 游标读取**调度状态**，其他节点显示未观察。只有扫描节点知道等待时间下界 `pending_since`，只有执行 Worker 的节点知道 `running_seconds`。等待派发时返回 `waiting_dispatch`。容量由同类制品共享，单个 Scope 不会返回 `waiting_capacity`。
- 加工表将**失败原因**和调度状态分开展示。优先显示加工 intent 的失败。若 intent 没有失败，原子记忆、画像和 Experience 的加工表及 `GET /v1/scopes/{scope_id}/processing-status` 会显示最早到期重试的来源。该来源的 `retry_failures` 为连续失败次数，`last_error_code`、`last_error_stage` 和 `last_error_at` 分别给出错误类别、观测边界和数据库 UTC 时间。不会返回异常正文或来源 ID。重启、主节点切换或其他来源成功都不会清除这项记录。该批次成功后，记录消失或改为展示下一个未解决的失败。旧记录可能缺少错误原因或时间。
- 所有待处理来源都在等待且游标无法登记新任务时，执行器显示 `retry_wait`。否则，有未处理材料但尚无请求时可显示 `dirty`。运行中的 Worker 或策略阻塞保留各自的状态。`next_check_seconds` 估算距**允许重试或下次策略检查**的秒数。实际执行时间仍由容量和调度决定。建议操作不会授予权限或改变重试行为。
- **检索指标与故障下钻**：检索指标覆盖 Memory、Atomic Memory、Topic Memory、通用 Artifact 搜索、上下文准备及带查询的 Skill library 请求（空结果计成功，无查询浏览不计入；缺少标注或宿主回执时相关性与采纳率保持未知；Experience 结果为累计观测，Skill 反馈次数不做去重）。升级该看板时需重启 Server 加载新代码、更新 `pc-flow.json` 与统计代理脚本，并将 `retrieval_family`、`retrieval_outcome`、`result_count`、`read_outcome` 合并入 Collector 白名单（本功能不开启自动遗忘或删除策略）。点击失败执行固定链接（关联原 worker 身份及失败前后 5 分钟）跳转对应日志与 trace 后，需同步核对调度确认代数、产物库存与新事件以确认恢复。
