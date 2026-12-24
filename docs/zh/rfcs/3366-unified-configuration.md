---
title: "RFC 3366：PowerContext 统一配置管理与更新机制"
description: "本提案说明 PowerContext 如何存储和管理共享配置，确定参数作用域，以及在运行、重启和升级时应用配置。"
---

- Proposal Name: `unified_configuration`
- Start Date: 2026-12-18
- RFC PR: [oceanbase/powercontext#3366](https://github.com/oceanbase/powercontext/pull/3366)

# PowerContext 统一配置管理与更新机制设计方案

**文档状态**　设计评审\
**设计基线**　PowerContext [`37b924f22`](https://github.com/oceanbase/powercontext/commit/37b924f22497dceedf228a14e244092ca87b79e5)\
**适用范围**　Server、Runtime、Inference、~~Gateway~~、Desktop

> 第 2 章和各模块的“当前方式”描述基线已有能力。配置参数表、配置版本表、Core 配置接口、Server 启动时的配置初始化与补齐机制和热更新流程均为拟议设计。下文的 5 秒是建议的后台检查周期，实际生效时间需要在部署环境中验证。
>
> 删除线标记暂缓实施的 Gateway 统一管理设计。Gateway 继续使用独立部署配置，现有能力发现、访问控制和请求处理规则保持有效。

**目录**

| 总体设计 | 管理与生效 | 部署与运维 | 恢复与落地 |
|---|---|---|---|
| [一、设计概述](#一设计概述) | [五、配置作用域](#五配置作用域) | [九、多进程与多副本一致性](#九多进程与多副本一致性) | [十三、故障处理与配置恢复](#十三故障处理与配置恢复) |
| [二、背景与现状](#二背景与现状) | [六、配置存储设计](#六配置存储设计) | [十、敏感配置管理](#十敏感配置管理) | [十四、落地计划](#十四落地计划) |
| [三、总体架构](#三总体架构) | [七、统一配置管理入口](#七统一配置管理入口) | [十一、各模块配置管理方案](#十一各模块配置管理方案) | [十五、设计取舍](#十五设计取舍) |
| [四、参数模型](#四参数模型) | [八、配置生效机制](#八配置生效机制) | [十二、升级、重启与维护迁移](#十二升级重启与维护迁移) | [十六、总结](#十六总结) |

---

## 一、设计概述

管理员可以通过一个入口查看参数来自哪里、修改适用于哪些进程，以及新值何时生效。例如，一次保存可以同时调整整个部署的向量召回权重和 `server-a` 的 Memory 后台并发、模型用量队列容量。使用默认权重的新混合检索和新派发的相关任务读取新权重。使用 `server-a` 的调度进程刷新后按新并发派发，队列容量在相关进程重启后生效。

整体方案采用以下设计。

| 设计维度 | 设计决策 |
|---|---|
| 参数定义 | 产品代码规定参数名称、类型、默认值、作用域及生效方式 |
| 配置存储 | 一个受管主库保存一套共享配置和按 `config_id` 区分的实例配置。配置参数表保存各项取值，配置版本表为每套配置各保存一条版本记录 |
| 配置管理 | 由 Core 提供统一管理入口，CLI、Dashboard、Desktop 复用 |
| 参数命名 | 全局唯一的扁平名称。各 Artifact Family 沿用现有独立参数名 |
| 参数分类 | 通过 `section` 单列区分所属模块 |
| 配置作用域 | `global` 由整个部署共享，`server` 按 `config_id` 独立配置。每个可写参数只属于一种作用域，不继承、不覆盖 |
| 生效方式 | `dynamic`、`static`、`readonly` |
| 配置读取 | API 按请求读表，调度进程统一检查版本，各调度器（Supervisor）独立应用规则。新 Worker 在派发时取得适用的动态业务参数 |
| 敏感信息 | 留在现有受保护来源，进程按需读取，统一配置不接收、不存储、不展示 |
| 兼容性 | 共享配置和每套实例配置分别初始化。各自首次初始化时优先采用显式设置，其余写入产品默认值。此后忽略对应的部署赋值，保留已有记录，缺失项在启动时按当前版本默认值补齐 |

**核心原则是每个参数只有一个权威配置来源。**

已接入的可写参数统一从配置参数表读取。部署输入和凭据仍由原入口管理，业务配置继续沿用所属模块的存储与权限。请求自身已有的选项只作用于当次操作，不写回配置参数表。

---

## 二、背景与现状

### 2.1 当前配置管理方式

下表使用各入口已有的名称。Server 和 Gateway 列出环境变量名，Runtime 和 Inference 列出嵌套参数名，Dashboard 列出它展示的配置。

| 模块 | 当前配置方式 | 两个实际配置项 | 当前更新方式 |
|---|---|---|---|
| Server | 环境变量、环境配置文件、启动参数 | `POWERCONTEXT_SERVER_LOGGING_LEVEL`、`POWERCONTEXT_SERVER_SOURCE_CONTENT_MAX_CHARS` | 大部分需要重启 |
| Runtime | Server 下的运行时配置 | `recall_vector_weight`、`memory_max_workers` | 大部分在启动时确定 |
| Inference | 模型、服务地址、凭据及推理参数 | `generation_model`、`generation_timeout_seconds` | 大部分需要重启 |
| Gateway | 独立环境变量 | `PC_GATEWAY_DEFAULT_SCOPE`、`PC_GATEWAY_MAX_CONCURRENT` | 启动时读取 |
| Dashboard | 展示部分运行配置 | `profile_cron`、`generation_concurrency` | 这两项只供查看，部分业务配置可在线修改 |
| Desktop | 本地连接设置及受管本机服务 | 连接名称、Server 地址 | 可在本机编辑，模型设置见第 11.5 节 |
| 本机 Ops | 受保护的环境文件及服务注册 | `http_port`、`dashboard_enabled` | 校验后切换配置，按需重启 |
| Prompt | Artifact 及其 Revision | `profile.generate`、`memory.extract` | 在线条件替换，生成不可变 Revision |
| Profile Policy | Scope 业务策略 | `generation_enabled`、`activation_mode` | 通过业务接口在线修改 |

现有 CLI 的 `config init` 负责创建或修改文件，`config show` 展示文件中的赋值，`config validate` 校验配置及必要的运行条件。保存文件不会触发服务重载，校验通过也无法证明实际模型或数据库可用。

本机 Ops 可变更受管服务的端口、Dashboard 开关、登录启动等设置，也有专门的本机模型检查和变更流程。当前尚无通用的远程部署配置管理接口。

相关依据见[配置 Server 环境](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/get-started/configure-server-environment.md)、[配置选项](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/configuration.md)、[本地 Server 运维工具](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/local-server-ops.md)、[Dashboard 运行信息](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/dashboard/runtime.py)、[Gateway 启动配置](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/gateway/crates/pc-gateway-app/src/main.rs)和 [Desktop 本机模型设置](https://github.com/oceanbase/powercontext/pull/3082)。

### 2.2 当前存在的问题

#### 配置管理入口分散

用户需要了解不同模块对应的环境变量、文件及管理入口，才能完成一次完整的配置调整。

配置文件中展示的参数值也可能与实际运行值存在差异。

#### 配置修改成本较高

调整召回权重、日志级别、后台任务并发等运行参数时，通常需要修改部署配置并重启服务。

对于持续运行的生产环境，这会增加运维成本和服务中断风险。

#### 缺少明确的生效状态

用户目前需要分别核实以下信息。

- 某个参数当前使用什么值。
- 当前值来自哪里。
- 修改是否已经生效。
- 哪些参数正在等待重启。
- 不同进程是否已经加载最新配置。

#### 多副本配置一致性缺乏保障

多副本部署依赖外部环境保证配置一致。不同副本之间即使存在配置差异，也可能正常启动。

例如，两个 API 副本使用不同的召回权重，同一 Scope 的请求可能因路由到不同副本而得到不同的排序。

#### 不同配置的变更风险差异较大

部分配置可以安全地作用于后续请求，部分配置涉及资源重建，还有部分配置涉及已有数据的身份、兼容性及处理所有权。

目前缺少统一的参数分类来表达这些差异。

---

## 三、总体架构

### 3.1 架构设计

```text
                 CLI / Dashboard / Desktop
                             │
                             ▼
参数定义（代码） ────► Core 配置管理
类型、默认值及约束      查询、校验、修改
                             │
                             ▼
                    现有数据库中的两张表
                  ├─ pc_config_parameters  配置参数表（参数值及赋值标记）
                  └─ pc_config_head        配置版本表（共享配置和各套实例配置的版本）
                             │
       ┌─────────────────────┼───────────────────────┐
       ▼                     ▼                       ▼
API 按请求读取动态值   调度进程检查版本并刷新    相关进程启动时读取静态值
                             │
                             ▼
                  派发时读取任务参数并交给 Worker
```

~~Gateway 启动时从 Core 获取允许下发的参数。~~

Core 负责配置管理，各模块决定何时可以安全采用新值。Server 和后台进程直接访问现有数据库。Desktop 和 Dashboard 通过 Core 读写共享参数和实例参数。Gateway 保留独立配置，详见第 11.4 节。

进程仍从原部署环境读取启动参数和所需凭据。凭据不进入图中的统一配置管理路径。已有业务配置继续由原业务接口处理。整个方案不引入独立配置中心或额外的外部服务。

### 3.2 配置存储职责

配置按照管理职责分为四类。

| 配置类别 | 权威存储 | 典型参数 | 修改入口 |
|---|---|---|---|
| 启动与部署配置 | 环境变量、`.env` | 数据库连接、监听地址、进程角色、实例配置标识 `config_id` | 部署环境、本机 Ops |
| 统一管理参数 | 配置参数表 | 召回权重、后台并发、队列容量 | Core 配置管理接口 |
| 敏感配置 | 受保护的 `.env`、环境变量、Secret | API Key、Token、签名密钥 | 部署环境、受保护的本机管理入口 |
| 业务配置 | 已有业务表 | Prompt、Profile Policy、采集目标 | 各业务管理接口 |

其中，非敏感的共享只读参数可以镜像到配置参数表中，供用户统一查询。

镜像只用于展示和一致性检查，其权威来源仍然是部署环境。

### 3.3 `.env` 与数据库的关系

每个参数完成接入时一次性移交管理权。每次启动都从部署环境读取 `config_id`，未指定时使用 `default`。该标识用于选择本进程的实例配置，不能通过统一配置接口修改。以下以各参数接入后的行为为例。

| 参数 | 权威来源 | 统一管理中的行为 |
|---|---|---|
| 数据库后端类型 | 部署配置 | 可展示共享的只读信息，连接串不进入配置参数表 |
| HTTP 监听端口 | 部署配置或本机 Ops | 只展示当前进程的运行值 |
| 日志级别、召回权重、Worker 并发 | 配置参数表 | 按参数定义的作用域修改配置值 |
| 模型用量队列容量 | 配置参数表 | 保存后等待相关进程重启 |
| Generation、Rerank、Decision 模型选择 | 配置参数表 | 拟按 `config_id` 分别保存完整模型标识，按 `static` 管理，兼容性要求见第 11.3 节 |
| Embedding Profile | 受管向量库的 `pc_server_storage_profile.embedding_profile` | 统一入口只读，启动时复用已有声明 |
| 模型服务地址和认证凭据 | 部署环境或受保护的本机配置 | 统一入口不导入、不展示、不修改 |

**共享配置和当前 `config_id` 的实例配置分别判断是否首次初始化。** 只有某套配置首次初始化时，才从启动配置读取属于它的受管可写参数。该套配置初始化后，对应的环境变量、文件赋值及兼容名称一律忽略，不校验旧值，不发出提示。缺失记录只按当前版本默认值补齐。

例如，`server-a` 的 Memory 并发已在库中改为 3，重启时忽略文件中的 `POWERCONTEXT_SERVER_RUNTIME_MEMORY_MAX_WORKERS=8`。`server-b` 首次启动时仍可用自己的显式设置初始化并发。

未接管的字段仍遵循各入口原有的优先级和校验规则。若同一 JSON 对象中还包含部署参数，仍需能解析该对象以读取这些字段。文件身份及格式要求保持不变。首次初始化和后续补齐规则见第 12 章。

---

## 四、参数模型

### 4.1 统一参数定义

参数定义由产品代码维护，随 PC 版本发布，负责描述参数的名称、类型、默认值、作用域、生效方式及校验规则。

每个纳入统一配置管理的参数都须明确以下属性。

| 属性 | 说明 |
|---|---|
| `name` | 全局唯一的参数名称 |
| `section` | 参数所属模块 |
| `description` | 参数含义及使用说明 |
| `data_type` | 参数数据类型 |
| `default_value` | 默认值 |
| `edit_level` | 参数修改及生效方式 |
| `level` | 可写参数的作用域，由产品定义为 `global` 或 `server`，见第 5.1 节 |
| 管理归属 | 由配置参数表管理，或只读展示部署信息及受管数据库中的声明 |
| 旧名称与适用版本 | 参数所属的配置首次初始化时，识别启动配置中的兼容名称 |
| 使用组件和读取时机 | 明确由请求、调度器、Worker 或启动过程使用。同一参数可以有多个使用方 |
| `constraints` | 取值范围、依赖关系及其他约束 |
| `unit` | 时间、容量等参数的计量单位 |

代码中的参数定义还规定哪些参数由统一配置管理接管，以及谁可以修改这些参数。

对于已接管的可写参数，主库中的配置参数表按作用域保存参数值和赋值标记。

已接入项的分类、类型和生效方式如有调整，应在升级时核对已有记录，确保与代码中的参数定义一致。

### 4.2 参数命名

参数名称采用**全局唯一的扁平命名方式**，统一使用小写字母、数字及下划线。

| 参数名称 | 所属模块 | 含义 |
|---|---|---|
| `logging_level` | server | 日志级别 |
| `source_content_max_chars` | server | 单条 Source 内容字符上限 |
| `recall_fts_weight` | runtime | 全文召回权重 |
| `recall_vector_weight` | runtime | 向量召回权重 |
| `memory_max_workers`、`profile_max_workers` 等 | runtime | 各 Family 的后台 Worker 并发上限 |
| `profile_schedule_enabled` | runtime | 仅控制 Profile 自动调度，默认关闭 |
| `memory_schedule_seconds`、`topic_memory_schedule_seconds`、`experience_schedule_seconds` | runtime | 对应 Family 的调度间隔，单位为秒。值为 `null` 时关闭自动调度 |
| `profile_cron`、`profile_timezone` | runtime | Profile 的调度时间及其时区 |
| `memory_worker_timeout_seconds`、`profile_worker_timeout_seconds` 等 | runtime | 各 Family 的 Worker 执行超时 |
| `model_usage_queue_capacity` | runtime | 模型用量队列容量 |
| `generation_model`、`rerank_model`、`decision_model` | inference | 生成、重排和决策分别使用的模型 |
| `embedding_profile` | inference | 受管向量库登记的向量空间声明，只读 |
| `generation_timeout_seconds` | inference | 生成请求超时 |
| ~~`gateway_max_concurrent`~~ | ~~gateway~~ | ~~Gateway 并发限制~~ |

参数名称不包含层级路径。各 Artifact Family 沿用 Runtime 现有的独立参数名。例如，`memory_max_workers` 和 `profile_max_workers` 分别控制 Memory 和 Profile 的并发上限。

查询和修改时直接使用上述参数名，无需另选 Family。旧名称只在首次初始化时按现有兼容规则解析，见第 12.2 节。

不同含义的参数即使分属不同模块，也必须使用不同名称。

### 4.3 参数分类

使用单列 `section` 对参数进行分类。

| section | 管理范围 |
|---|---|
| `server` | Server 服务、访问、日志、网络及运行限制 |
| `runtime` | 召回、上下文组装、Artifact 处理及后台调度 |
| `inference` | 模型选择、只读 Embedding Profile，以及可独立管理的推理超时、批量大小和请求预算 |
| ~~`gateway`~~ | ~~Gateway 的共享运行参数~~ |
| `desktop` | 预留给由 Server 下发的 Desktop 共享策略 |

`section` 表示参数属于哪个模块，`level` 表示参数适用于哪些 Server。例如，`logging_level` 属于 Server 模块，可以按实例设置。`recall_vector_weight` 属于 Runtime 模块，由整个部署共享。

Desktop 的窗口大小、主题、个人偏好等继续保存在本地。

### 4.4 参数修改级别

先确定参数是否交给 Core，再用 `edit_level` 描述它的修改和生效方式。

| edit_level | 统一入口可执行的操作 | 生效条件 |
|---|---|---|
| `dynamic` | 修改配置值 | 使用该参数的组件在运行中采用新值，无需重启 |
| `static` | 修改已接入项的配置值 | 相关进程下次成功启动并加载 |
| `readonly` | 查看允许公开的部署信息或数据库声明 | 由部署环境或原有维护流程决定 |

#### dynamic

`dynamic` 表示参数可以在线生效。加载方式由使用该参数的组件决定，见第 8.3 节。候选项包括召回权重、上下文组装限制及后台并发上限。只有通过第 14 章的加载、切换、在途工作保护及失败恢复验证后，才能标记为 `dynamic`。

#### static

需要重新建立队列、连接等资源的参数先按 `static` 处理。保存后，正在运行的进程保留原值。查询时，只有确认该进程的实际值与期望值不同时，才标明待重启。

Generation、Rerank 和 Decision 的模型选择按 `static` 管理，具体规则见第 11.3 节。静态分类仅说明不能热更新。已有数据与新配置不兼容时，Server 仍会拒绝启动。切换和迁移方案由独立 RFC 设计。

#### readonly

只读项可来自部署环境或受管数据库，例如数据库后端类型、进程角色、后台处理模式及 Embedding Profile。

统一配置管理不为凭据定义参数，也不创建相应的只读条目。

---

## 五、配置作用域

### 5.1 作用域定义

**配置只有 `global` 和 `server` 两种作用域。** 参数定义决定 `level`。每个可写参数只有一种作用域，不跨作用域继承或覆盖。

| `level` | `config_id` 示例 | 适用范围 |
|---|---|---|
| `global` | — | 连接同一主库的所有 Server 共用一份值 |
| `server` | `server-a` | 选用同一 `config_id` 的 Server 共用一份值，不同标识独立设置 |

例如，`recall_vector_weight` 在整个部署中只有一个值。`memory_max_workers` 可以在 `server-a` 上设为 3，在 `server-b` 上设为 8。两个 Server 在未指定融合策略时使用同一组默认召回权重，后台进程按自己选定的配置限制 Memory 并发。

`global` 参数不指定 `config_id`，文中以“—”表示。`server` 参数必须归属一个具体的 `config_id`。这里的 `global` 描述配置的适用范围，与后台处理的 `global`、`dedicated` 模式无关。

#### 实例配置标识 `config_id`

建议新增可选部署参数 `POWERCONTEXT_SERVER_CONFIG_ID`，通过环境变量或 `.env` 指定，沿用启动入口现有的来源优先级。它在同一主库内标识一套可由多个进程共用的实例配置。按业务需要分配稳定的标识，不根据主机名、进程角色或参数值自动推断。角色为 `all`、`api` 或 `background` 的 Server 均按相同规则选择配置。

| 部署需求 | 启动设置 | 实例配置 |
|---|---|---|
| 使用同一套配置 | 均未指定 | 共用 `default` |
| 每个 Server 独立配置 | 分别指定 `server-a`、`server-b` | 分别读写各自的记录 |
| 同类副本共用配置 | 两个副本指定 `high-spec`，其余指定 `standard` | 同组共享，两组独立 |

未指定时使用 `default`，与显式指定 `default` 等价。其他标识不会继承 `default` 的值。标识按大小写精确匹配，显式空值无效。

实例重启或替换时沿用原标识。更换标识后，下次启动使用对应的已有配置，或在该标识首次使用时初始化一套新配置。不会复制、重命名或删除原配置。移除显式标识等同于改用 `default`。

同一主库的副本共用[持久化 Server 身份](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/identity.py#L42-L52)，[遥测标识](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/telemetry.py#L24-L28)随进程生成。两者都不用于选择实例配置。`config_id` 不参与认证、授权或 Lease 选举。

### 5.2 典型参数的作用域

一次请求可能读取主 Scope 和多个引用 Scope。召回权重、召回阈值及上下文组装限制在整个部署共享，同一请求中的各 Scope 使用同一组参数。

下表列出典型参数的作用域。完整范围由各参数定义中的 `level` 确定，接入范围及交付计划见第 11 章和第 14 章。

| 参数 | `global`（部署共享） | `server`（按 `config_id` 区分） |
|---|:---:|:---:|
| `logging_level` | — | ✓ |
| `recall_fts_weight` | ✓ | — |
| `recall_vector_weight` | ✓ | — |
| 召回阈值及扩展轮次 | ✓ | — |
| `context_assembly_max_entries` | ✓ | — |
| `memory_max_workers`、`topic_memory_max_workers`、`profile_max_workers` 等 | — | ✓ |
| `profile_schedule_enabled` | ✓ | — |
| `memory_schedule_seconds`、`topic_memory_schedule_seconds`、`experience_schedule_seconds` | ✓ | — |
| `profile_cron`、`profile_timezone` | ✓ | — |
| `memory_worker_timeout_seconds`、`topic_memory_worker_timeout_seconds`、`profile_worker_timeout_seconds` 等 | — | 候选 |
| `model_usage_queue_capacity`、`generation_concurrency` | — | ✓ |
| `generation_model`、`rerank_model`、`decision_model` | — | 候选 |
| ~~`gateway_max_concurrent`~~ | ~~✓~~ | ~~—~~ |

“候选”表示建议按该作用域接入，须先通过第 14 章的兼容性验证。验证通过前保留原管理方式。提交的作用域与参数定义不匹配时，拒绝整批修改。

同一个 Family 可以有不同作用域的参数。例如，`memory_schedule_seconds` 由整个部署共享，确保 Lease 转移后仍使用同一处理周期。`memory_max_workers` 由各实例配置决定，便于按机器容量设置并发上限。Worker 并发须为正整数，超时须为正数。

### 5.3 按作用域读写

管理员将 `server-a` 的 `memory_max_workers` 从 1 改为 3。使用 `server-a` 的所有副本共享新值。`server-b` 的同名参数和 `server-a` 的其他参数均保持原值。

| name | level | config_id | 修改前 | 修改后 |
|---|---|---|---:|---:|
| `recall_vector_weight` | `global` | — | 1.5 | 1.5 |
| `memory_max_workers` | `server` | `server-a` | 1 | 3 |
| `memory_max_workers` | `server` | `server-b` | 8 | 8 |
| `topic_memory_max_workers` | `server` | `server-a` | 10 | 10 |
| `profile_max_workers` | `server` | `server-a` | 4 | 4 |

如需调整多个实例配置或多个 Family 的并发上限，在一次提交中分别指定参数名、`config_id` 和取值，沿用第 7.3 节的批量修改规则。新标识不会继承其他实例配置的值。

### 5.4 默认赋值与显式赋值

`is_explicit` 记录赋值来源，供查询和升级时区分默认赋值与显式赋值。两种情况下，期望值都取自该记录的 `value`。

| 赋值方式 | `is_explicit` | 如何确定 |
|---|---|---|
| 默认赋值 | `false` | 所属配置首次初始化时未显式指定值，或初始化后按当前版本默认值补齐缺失记录 |
| 显式赋值 | `true` | 所属配置首次初始化时用户已显式指定值，或管理员通过统一入口设置了该值 |

例如，Profile 默认并发为 4。管理员显式设为 4 后，`value` 仍为 4，`is_explicit` 变为 `true`。后续升级若只调整默认赋值，就保留这条显式设置。

**显式设置也可以是业务允许的 `null`。** 例如，Memory 的自动处理间隔可以按下表修改。

| 操作 | 表中记录 | 刷新后的行为 |
|---|---|---|
| 设置 `memory_schedule_seconds=60` | 60 | 开启自动调度，间隔 60 秒 |
| 改为 120 | 120 | 按 120 秒间隔调度 |
| 设为 `null` | 保留值为 `null` 的记录 | 关闭自动调度 |

Profile 通过 `profile_schedule_enabled` 控制启停。设为 `false` 时保留 Cron 和时区。

参见[现有 Runtime 参数及 Family 默认值](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/config.py)。

---

## 六、配置存储设计

**一个受管主库保存一套部署共享配置，每个已初始化的 `config_id` 各有一套实例配置。** 每个 Server 在运行时只使用共享配置和自己选定的实例配置。

| 表名 | 职责 |
|---|---|
| `pc_config_parameters` | 保存可写参数在各作用域的值、赋值标记及共享只读参数镜像 |
| `pc_config_head` | 一条共享版本记录，每个已初始化的 `config_id` 各一条实例版本记录。启动时判断初始化状态，后台运行时发现变更 |

两张表均不使用 `deployment_id`。访问控制中的 `access.deployment_id` 用于标识授权资源，持久化的 `server_id` 用于标识 Server。两者都不参与配置查找。按既有维护流程轮换 Server 身份后，主库中原有配置仍可使用。访问控制始终执行其自身的身份和权限检查。

复用持久化 SQLite、embedded SeekDB 和 OceanBase 的受管存储。临时内存数据库不提供跨重启保存保证。

参见[访问控制的部署标识](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/configuration.md)、[持久化 Server 身份](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/identity.py)和[身份轮换入口](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/cli.py)。

### 6.1 配置参数表 `pc_config_parameters`

| 字段 | 说明 |
|---|---|
| `name` | 全局唯一的参数名称 |
| `section` | 参数所属模块 |
| `level` | 该参数定义的作用域，`global` 或 `server` |
| `config_id` | `server` 参数所属的实例配置标识。`global` 参数不适用 |
| `value` | 该对象的配置值，或允许展示的只读镜像值 |
| `is_explicit` | 布尔值，表示该记录是否为显式赋值。只读镜像不适用 |
| `data_type` | 参数类型 |
| `edit_level` | 参数修改级别 |
| `updated_at` | 最后更新时间 |
| `updated_by` | 最后更新者 |

配置参数表以 `level`、`config_id`、`name` 作为联合唯一键。每个 `global` 参数在主库中只有一条记录，每个 `server` 参数在每个已初始化的 `config_id` 下各有一条记录。

`global` 记录的 `config_id` 在两张表中统一存为空字符串，避免空缺标识导致重复记录。管理入口写入 `global` 参数时省略该字段，查询时显示为“—”。`server` 记录使用非空标识，`default` 也按普通实例标识处理。

写入时校验 `level` 与参数定义一致。`config_id` 按大小写精确匹配，长度超限时拒绝写入，不截断。

**如何查询配置**

读取 `server-a` 的 Memory 并发时，按 `server`、`server-a`、`memory_max_workers` 精确定位一条记录。读取该实例适用的全部受管参数时，分别取 `global` 记录和 `server` 下 `config_id=server-a` 的记录。两组参数名互不重复，无需判断覆盖顺序。

跨实例比较同一参数时，直接按 `name` 筛选。按参数名筛选与按联合键精确读取的查询条件不同，接入前须在三种后端分别验证查询计划和标识的精确比较。

**配置参数表示例**

| name | section | level | config_id | value | is_explicit | edit_level |
|---|---|---|---|---|---|---|
| `logging_level` | server | server | `server-a` | INFO | false | static |
| `recall_fts_weight` | runtime | global | — | 1.0 | false | dynamic |
| `recall_vector_weight` | runtime | global | — | 1.5 | true | dynamic |
| `memory_max_workers` | runtime | server | `server-a` | 3 | true | dynamic |
| `memory_max_workers` | runtime | server | `server-b` | 8 | true | dynamic |
| `topic_memory_max_workers` | runtime | server | `server-a` | 10 | false | dynamic |
| `profile_max_workers` | runtime | server | `server-a` | 4 | false | dynamic |
| `model_usage_queue_capacity` | runtime | server | `server-a` | 512 | true | static |
| `processing_mode` | runtime | global | — | global | — | readonly |

示例中的并发记录对应第 5.3 节修改后的结果。`dynamic` 以第 14 章的热更新验收通过为前提。

配置参数表中的类型、分类、作用域和修改级别均来自代码中的参数定义。调用方按第 7.3 节指定参数、适用范围和取值，`is_explicit` 由系统确定。Server 启动时按第 12 章初始化配置表或补齐缺失的可写参数记录。运行期间缺少必要记录时报告配置异常，不补写记录，也不改用代码默认值。

### 6.2 配置版本表 `pc_config_head`

配置版本表以 `level` 和 `config_id` 作为联合唯一键。所有 `global` 参数共用一条版本记录。`server` 参数按 `config_id` 各有一条版本记录，无需为各个 Family 分别维护版本。

| `level` | `config_id` | `revision` 示例 |
|---|---|---:|
| `global` | — | 10 |
| `server` | `server-a` | 4 |
| `server` | `server-b` | 7 |

每套配置首次初始化时，在同一事务中创建其版本记录和全部受管可写参数记录。版本记录存在即表示该套配置已初始化。缺少个别参数记录不会触发重新初始化，处理规则见第 12.2 节。

| 字段 | 说明 |
|---|---|
| `level` | `global` 或 `server`，与配置参数表一致 |
| `config_id` | 含义和取值规则同第 6.1 节 |
| `revision` | 该套配置当前已提交的版本号，不与其他配置的版本号比较 |
| `updated_at` | 最后更新时间 |

同一后台进程内的调度器共用一次查询，读取共享配置和当前 `config_id` 的两个版本号。各 Supervisor 独立记录自己成功采用的版本。版本号不作为管理员提交的前置条件，也不表示全部组件已经生效。

- 同一事务保存参数值、`is_explicit` 和配置版本。即使数值不变，首次显式赋值也会将标记从 `false` 改为 `true`，配置版本随之推进。
- 一批修改在同一事务内提交。每套有实际变化的配置只推进一次版本。例如，同时修改部署召回权重和 `server-a` 的两项参数，共享版本从 10 变为 11，`server-a` 从 4 变为 5，`server-b` 仍为 7。重复提交相同值和标记、预检查、校验失败及事务回退都不推进版本。

### 6.3 只读参数镜像

共享且非敏感的只读参数可以写入配置参数表，方便统一查看。

- 数据库后端类型。
- Artifact 处理模式。
- 已声明的处理能力。

只读镜像由部署初始化或受控维护流程更新。普通副本启动时进行一致性检查，发现差异时报告冲突，避免后启动的副本覆盖已有部署信息。

端口、监听地址、进程角色和选用的 `config_id` 由当前进程提供，不为这些本机属性创建配置记录。主库中的 `config_id` 只表明对应配置已初始化，不能据此判断哪些进程在线。

Embedding Profile 直接读取受管向量库已有的声明，不在 `pc_config_parameters` 中复制整份声明或拆分保存各字段。

### 6.4 配置历史

初期不增加独立的配置历史表。

配置参数表只保留现有记录最后一次修改的时间及操作者。配置版本无法还原历史值。

需要回退时，重新设置已知正确的值。

因此，初期不提供任意历史版本的一键回滚能力。

---

## 七、统一配置管理入口

### 7.1 管理接口

拟由 Core 提供以下管理接口。

| 操作 | 接口 | 用途 |
|---|---|---|
| 查询配置 | `GET /v1/config` | 查询参数定义和期望值。查询指定参数时按第 8.4 节补充运行信息 |
| 修改配置 | `PUT /v1/config` | 批量修改已有参数 |

管理接口支持按模块、参数名称、`level` 和 `config_id` 筛选。用户可以列出已初始化的实例配置。管理入口只能修改已有记录，不能创建新标识或改变进程选用的标识。

按名称列出同一 `server` 参数在各套实例配置中的值时，可省略 `config_id`。要查看某个实例参数的生效情况或修改取值，必须明确指定 `config_id`，包括 `default`。查询或修改单条 `global` 参数时不指定 `config_id`。管理请求的目标由上述条件确定，不随处理请求的 API 副本变化。

CLI 的 `config show --live`、`config set` 与 Dashboard、Desktop 复用上述契约。现有 `config show --env-file` 和 `config validate --env-file` 继续面向文件。

### 7.2 配置查询

列表直接展示参数名、作用域、实例配置标识和配置值。查询指定记录时，根据第 7.4 节的权限和第 8.4 节的规则补充运行信息。

| 查询目的 | 筛选条件 | 示例结果 |
|---|---|---|
| 查看部署共享参数 | `level=global` | 包含 `recall_vector_weight` 等共享参数 |
| 查看 `server-a` 的实例参数 | `level=server`，`config_id=server-a` | 包含 `server-a` 的日志级别和各项并发上限 |
| 对比各实例配置的 Memory 并发 | `name=memory_max_workers` | `server-a` 为 3，`server-b` 为 8 |

查询结果包含以下字段。

| 字段 | 含义 |
|---|---|
| `name` | 参数名称 |
| `section` | 所属模块 |
| `default_value` | 当前版本为该参数及适用对象定义的产品默认值，仅供参考 |
| `desired_value` | 该对象的期望值，取自对应的配置记录 |
| `effective_value` | 查询指定参数时能够核实的运行值，无法确认时标为未知 |
| `source` | 默认赋值、显式赋值、只读部署信息或受管数据库声明 |
| `level` | 参数的作用域，`global` 或 `server` |
| `config_id` | 实例配置标识，`global` 参数不适用 |
| `edit_level` | 修改级别 |
| `pending_restart` | 查询静态参数时，能确认实际值才判断是否需要重启 |
| `revision` | 该记录所属的共享配置或实例配置的版本号，保存时无需回传 |

下例展示具备观察权限的用户在第 7.3 节的三项修改提交后查询的结果。向量召回权重由部署共享。Memory 并发和队列容量查询 `server-a`，示例中的副本均使用该标识。

| 参数 | 默认值 | 期望值 | 可核实的运行值 | 观察范围 | 查询说明 |
|---|---:|---:|---:|---|---|
| 向量召回权重 | 1.0 | 1.5 | 1.5 | 使用部署共享权重的新混合检索 | 新操作按需读取 |
| Memory Worker 并发 | 1 | 3 | 1 | 已取得运行状态的调度进程 | 当前仍按 1 派发 |
| 模型用量队列容量 | 256 | 512 | 256 | 当前进程 | 待重启 |
| 模型用量队列容量 | 256 | 512 | 未知 | 未取得运行状态的其他副本 | 无法判断是否待重启 |

对于可写参数，`source` 根据记录的 `is_explicit` 确定。例如，Profile 并发的期望值和产品默认值都是 4 时，查询结果仍能区分默认赋值和显式赋值。

运行值必须标明实际进程或组件。即使两个进程使用同一 `config_id`，也可能在不同时间生效。无法核实其他进程的运行值时标为未知。

### 7.3 配置修改

一次提交可以同时修改不同作用域的参数。下表对应第 7.2 节的三项修改。作用域由参数定义确定，不能通过提交不同的 `level` 改变。表中的“—”表示不传 `config_id`。

| name | level | config_id | value |
|---|---|---|---:|
| `recall_vector_weight` | `global` | — | 1.5 |
| `memory_max_workers` | `server` | `server-a` | 3 |
| `model_usage_queue_capacity` | `server` | `server-a` | 512 |

1. 检查权限、接入状态、可写性、类型和取值范围。提交的 `level` 须与参数定义一致。`global` 参数不得指定 `config_id`，`server` 参数必须指定已初始化的 `config_id`。同一批次不得重复指定同一条记录。
2. 根据数据库现值和本批变更，校验变更后的完整有效组合。只校验已有明确规则的依赖。例如，Memory 活跃条目上限不能超过清单条目上限。无法可靠校验的组合暂不开放。
3. 仅预检查时，返回影响范围和重启要求，不写入。正式提交时，在同一事务中校验、保存参数值和赋值标记，并按第 6.2 节更新版本。任一项失败则整批不保存。
4. 保存成功时只返回提交结果和期望值，不判断各组件是否生效。需要了解运行情况时，单独查询对应参数。

客户端只提交要设置的项目。Server 将这些项目按显式赋值保存，未提交的项目保留原值和赋值标记。多人修改同一条记录时，**以数据库最后一次成功提交的值为准**。调用方无需提供版本号。不同记录之间已有的约束在提交时仍须成立。

#### 写入时如何保证已有约束

**违反约束就直接报错，整批不保存，版本不变。** 错误指出参数名称、适用范围及违反的具体规则。预检查、保存和初始化使用相同的校验规则。

- 两项召回权重可分别设置。提交时按整批修改后的值判断，即使多人并发修改，也要保证两项权重不会同时为零。只对涉及同一约束的写入做相应的并发控制。
- 运行时发现遗漏的非法组合时，依赖该值的新操作明确失败。后台进程刷新配置失败时按第 8.3 节处理。不得自行改值或静默退回默认值。

Prompt、Profile Policy 等业务配置保留原有的条件写入和版本规则。

### 7.4 权限管理

PC 的 `server.admin` 不隐含 `server.observe` 或 `scope.read`。本方案复用现有权限，单独定义配置接口允许查看的字段，不改变其他业务接口的授权关系。

| 操作 | 拟议权限 |
|---|---|
| 查询允许公开的参数定义、作用域、`config_id`、当前配置值、来源及期望值 | `server.observe` 或 `server.admin` |
| 查看组件生效值、待重启信息和运行诊断 | `server.observe` |
| 预检查和修改已接入的参数 | `server.admin` |

仅持有 `server.admin` 的用户可以在页面查看和修改受管参数，查看组件生效值和运行诊断还需 `server.observe`。仅持有 `server.observe` 的用户可以查看允许公开的配置和运行状态，不能修改参数。页面和写入回执都只返回当前用户有权查看的字段。

首批没有 Scope 级赋值，查询接口不列出 Scope ID。将来若开放 Scope 级配置，查询具体记录还须检查该 Scope 的 `scope.read`。列表、筛选、预检查和错误消息均不得泄露不可见的 Scope。修改仍需 `server.admin`。

关闭认证的个人部署仅允许通过可信本机管理入口写入。无法确认本机管理边界时拒绝写入，不新增远程匿名修改能力。

参见[现有 Access 权限边界](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/rfcs/1396_handoff_access_control.md)。

---

## 八、配置生效机制

**保存成功**意味着 Core 已把整批变更写入主库。**配置生效**意味着使用它的组件已经采用新值。因此，同一批修改中的各项参数可能处于不同的生效状态。

### 8.1 保存后，组件从哪里取值？

Server 启动时按第 12 章初始化或补齐共享配置和本进程选定的实例配置。业务操作按参数定义读取唯一对应的记录，调用方不能指定其他 `config_id`。运行期间缺少必要记录或读取失败时报错，不跨作用域或标识取值，也不改用默认值或旧环境变量。

配置记录中保存的值称为**期望值**，组件实际使用的值称为**生效值**。

只读项由原入口管理，镜像仅供查看和核对。已有业务配置仍按各自的规则生效。

### 8.2 静态参数为什么需要重启？

进程在初始化组件时读取静态参数。例如，队列容量在队列创建时就已确定。保存新的容量不会自动重启服务，也不会改变现有队列。只有重启相关进程并按新容量建好队列，修改才会生效。

进程启动时先用部署配置连接主库，确认配置表结构可用后，按第 12 章读取或确定参数值。依赖这些值的启动检查必须使用合并后的有效配置。例如，未显式声明处理能力时，PC 会根据 Generation 模型[推断处理能力](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/processing_registry.py#L47-L69)。因此，Server 必须先确定模型，再将推断结果与[库中登记的处理能力](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/persistence/migrations/server_resources/server_domain.py#L143-L150)核对。读取、校验或初始化失败时，受影响的组件不能就绪。

连接主库所需的设置始终由部署环境提供。其他在启动早期就要用到的参数，只有能在主库就绪后安全调整，才适合交给统一配置管理。例如，PC 先[初始化日志](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/cli.py#L894-L914)，再[检查存储是否就绪](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/factory.py#L223-L235)。本方案建议启动初期先用产品默认日志级别，主库就绪后再采用配置中的级别。

### 8.3 动态参数怎样在运行中更新？

**组件根据自己使用配置的方式加载新值。** 请求和任务在一次操作中使用同一组值。调度器要跨多次派发使用一组规则，因此会定期检查这些规则是否变化。

#### 请求处理和任务派发时按需读取

请求需要动态参数时，API 进程从主库批量读取所需的值，整次请求使用同一组配置。无关请求不查配置参数表。API 进程不跨请求缓存这些值，也不轮询配置版本。

例如，两项召回权重不能同时为零。写入时按第 7.3 节校验。请求或任务使用这两项权重时，在同一事务中读取同一版本的两个值，整次操作都使用这组值。

当前 PC 在[组装后台处理器时](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/composition.py#L1098-L1119)就确定了交给 Worker 的配置。本方案把动态业务参数的读取移到任务派发时。派发进程从主库读取本次任务所需的配置，随任务交给 Worker。Worker 在本次执行期间使用这组值，不自行轮询。

读取或校验失败时，依赖这些参数的请求报错，相关任务暂缓派发。已接纳的任务和剩余重试预算都要保留，恢复规则见第 9.3 节。

#### 调度器按配置版本刷新规则

调度器（Supervisor）在多次派发之间保留当前规则。例如，派发一项使用默认混合检索的任务时，调度器先用已加载的并发上限判断能否派发，再为本次任务读取召回权重。

1. **首次加载。** 调度器每次取得处理权，都要读取整组规则及其对应的版本。校验并采用这组规则后，才开始接纳和派发新任务。
2. **检查版本。** 后台进程定期用一次查询读取共享版本和当前 `config_id` 的实例版本。各 Supervisor 将查询结果与自己上次成功采用的两个版本号比较。两者均未变化时继续使用当前规则。仅其他 `config_id` 发生变化时，本进程无需刷新。
3. **重新加载。** 任一版本发生变化时，从同一份数据库快照读取适用的整组规则和两个版本号。
4. **切换或重试。** 校验通过后，在下一轮工作开始前整组切换。只有切换成功或确认规则未变才同时记下两个版本号。读取失败、版本记录缺失或应用失败时，保留上次成功采用的版本，下次独立重试。

**刷新规则只影响后续的调度决策。** 队列、在途任务、重试次数和等待时间、剩余预算和处理进度都要保留。PC 现有的[处理绑定替换流程](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/artifact_processing.py#L890-L920)会终止在途 Worker，不能直接用于刷新规则。

刷新失败时，仍持有处理权的调度器可以沿用上次成功加载的规则。没有可用规则时暂停接纳和派发新任务。失去处理权时按第 9.4 节停止相关工作。

配置检查独立于业务调度。即使业务空闲，每个后台进程也要定期检查配置版本，但检查本身不会触发业务扫描。这会给[现有 SQLite 调度方式](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/rfcs/1515_artifact_processing_supervisor.md#L464-L474)增加空闲期间的版本查询，检查周期及开销见第 15.1 节。

### 8.4 查询指定参数时，Server 能确认什么？

保存成功时只返回提交结果和期望值。查询指定参数时，Server 根据组件的实际使用情况提供下列信息。

| 修改级别 | 查询时能确认什么 | 示例 |
|---|---|---|
| `dynamic` | 新操作会读取的值，或指定组件当前采用的值 | 使用部署共享权重的新检索可读取新值，调度器在刷新前仍可能按旧并发上限派发 |
| `static` | 指定进程实际使用的值及是否需要重启 | 队列当前容量为 256，期望值为 512，需要重启该进程 |
| `readonly` | 原管理入口允许公开的部署信息 | 数据库后端类型 |

在途操作仍使用已取得的值。一个进程的运行值只代表该进程。无法核实指定组件的运行值时标为未知。

---

## 九、多进程与多副本一致性

### 9.1 配置同步模型

**连接同一主库的副本共用 `global` 配置。使用相同 `config_id` 的副本还共用同一套 `server` 配置。** 每个进程独立采用新值，具体生效方式见第 8 章。

SQLite 和 embedded SeekDB 采用单宿主 `all` 部署，同一 Server 进程负责 API 请求和后台调度。OceanBase 还可以将这两项职责拆分到 `api` 和 `background` 进程。拆分进程不会改变参数的作用域，进程角色与 `global`、`dedicated` 两种调度模式相互独立。

多个副本同时启动时，每套配置只允许一个副本成功提交整套初值。数据库事务和唯一约束防止重复初始化。若其他副本先提交，当前副本重新读取并校验已提交的值。若仅共享配置已初始化，仍需初始化自己选定的实例配置。

例如，两个 `all` 副本分别使用 `server-a` 和 `server-b`，`memory_max_workers` 分别设置为 3 和 8。无论谁先提交共享配置，两个副本分别保留 3 和 8。若两者都使用 `default`，两个副本都使用最先成功提交的那套实例配置。

同一套配置并发补齐时，不覆盖已有记录，也不为同一次补齐重复推进版本。后续修改通过统一配置管理入口提交。

**TODO　核实分离部署的升级输入。** API 与 Background 使用不同标识时，各自初始化实例参数。仍需核对哪些部署共享参数可能只在一侧显式设置。若另一侧先提交共享默认值，后启动的副本不会自动补入该显式设置。

例如，管理员只需修改一次 Runtime 的全局召回权重。提交后，无论请求路由到哪个 API 副本，使用默认权重的新混合检索都会从主库读取新值。后台进程在派发需要这些权重的任务时读取同一份配置并交给 Worker。在途请求和任务继续使用已取得的值。

例如，模型选择按实例接入后，修改 `server-a` 的 Generation 模型只影响选用这套配置的进程。使用该模型的 API 和后台进程分别重启并通过校验后采用新模型。分批重启期间，同一标识下的副本也可能使用不同模型。其他 `config_id` 的模型选择保持不变。

Dashboard 和 Desktop 通过 Core 提交变更，按需查询指定参数的生效情况。~~Gateway 启动时从 Core 读取允许下发的共享参数，重启后生效。~~ Gateway 继续使用独立部署配置（第 11.4 节）。

### 9.2 配置版本与生效状态

每个 Supervisor 仅在本次持有 Lease 期间记住自己成功采用的两个版本号，下文用 `(共享版本, 实例版本)` 表示。API 不跨请求保存动态配置版本。静态参数仍须比较各进程实际启用的值与对应期望值。

沿用第 6.2 节的例子，`server-a` 对应的版本从 `(10, 4)` 变为 `(11, 5)`，`server-b` 从 `(10, 7)` 变为 `(11, 7)`。两个副本的新请求都能使用新权重，只有 `server-a` 的队列容量发生变更。`dedicated` 模式下，`server-a` 的调度器可能处于以下状态。

| Supervisor | 上次成功应用的调度版本 | 下一轮行为 |
|---|---:|---|
| Memory | `(11, 5)` | 按新并发额度继续派发 |
| Profile | `(11, 5)` | 规则没有变化，继续按原计划检查 |
| Topic Memory | `(10, 4)` | 本次刷新失败，保留旧规则，下次检查时重试 |

在后台处理的 `global` 模式下，全部绑定由同一个 Supervisor 管理，整组调度规则一起成功或一起保留旧值。两种模式都无需为每个 Family 增加数据库版本行。

复用组件自身可提供的运行信息，不增加实例状态表。查询方无法核实独立后台进程或其他副本时，将对应运行值标为未知，不通过配置版本推断。

### 9.3 Worker 一致性

新派发的 Worker 可能为 Topic Memory 检索历史候选，也可能执行其他依赖召回策略的任务。仅更新 API 请求路径，后台仍可能沿用启动时的权重。

| 所需配置 | 派发时采用的值 |
|---|---|
| 调度额度、Worker 超时 | 派发进程的 Supervisor 已采用的实例参数。例如，Memory 并发取当前 `config_id` 的 `memory_max_workers` |
| 召回权重等动态业务参数 | 调度进程在派发时按任务需要，从主库一次批量读取已提交的适用值。召回权重只取 `global` 配置 |
| 队列容量、模型选择等静态参数 | 派发进程实际启用的值，不提前使用待重启值。Worker 不自行选择 `config_id` 或初始化配置 |

以第 7.2 节为例，新的 Topic Memory 任务若需要默认混合检索，派发时读取到新值便使用向量权重 1.5，无需等待下一轮调度版本检查。此前已派发的任务沿用原值。即使调度规则暂时仍是旧版本，也不能用旧的启动配置替代本次所需的动态业务参数。

Worker 在本次执行期间保持配置稳定。重试、恢复及跨进程接管优先遵守已经持久化的输入、预算、进度和任务承诺，只有未被任务契约固定的动态项才在重新派发时读取。读取或校验失败时暂停本次派发，保留任务和已有预算，不把本次读取失败计为一次 Worker 执行。

参见 [Topic Memory 后台处理](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/topic_memory_processing.py)和[检索融合规则](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/persistence/topic_memory.py)。

### 9.4 Lease 与处理所有权

后台处理的 `global` 和 `dedicated` 模式继续复用已有的 Lease 和所有权检查。修改调度周期、并发或超时不触发 Lease 重新分配。

故障转移时，新接管者先确认所有权，加载共享调度规则和自己选定的实例配置，再按持久化进度恢复调度。例如，`server-b` 的 Memory 并发为 8，`server-a` 为 3。由 `server-a` 接管时，新派发按 3 执行，已接受任务和剩余预算按第 9.3 节保留。

`config_id` 不改变 Lease 的竞争范围。同一处理范围仍由持有 Lease 的进程负责，各副本的并发额度不相加。失去 Lease 的进程按已有规则停止相关工作，任何本地旧配置都不能延长其所有权。处理模式、能力及绑定关系的变更仍受原有维护要求约束。

参见[后台处理与调度契约](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/rfcs/1515_artifact_processing_supervisor.md)。

### 9.5 参数应用失败

- API 读表失败时，依赖该配置的操作失败。其他请求不受这次配置读取失败直接影响。
- 某个 Supervisor 刷新失败时，仍持有 Lease 且已有有效规则才可沿用旧规则。首次加载或接管失败时暂停该 Supervisor 的新准入和派发，其他持有有效 Lease 且已完成加载的 Supervisor 继续运行。
- 派发所需的动态业务参数读取失败时，受影响的任务等待重试。不能使用默认值替代读取失败的配置。
- 启动所需的静态参数无法加载时，相关组件不能就绪。
- 各组件报告自己能够确定的失败原因和状态。单个组件失败不能把本地旧值写回数据库，也不能替其他副本回退。

---

## 十、敏感配置管理

### 10.1 进程按需读取

Provider API Key、Server 和 Gateway 认证凭据、签名与验证密钥、数据库密码、认证请求头等继续由部署方或现有受保护的本机入口管理。个人部署可使用受保护的环境文件，集群部署可使用 Kubernetes Secret 等现有设施。

运行进程只从原有来源读取所需凭据。统一配置功能不引入新密钥，不提供凭据托管、多副本密钥比对或轮换。部署方仍负责保证共享凭据符合原有使用要求。

### 10.2 统一配置接口的边界

- 代码中的参数定义、配置参数表和配置版本表均不包含凭据及其派生值。
- Core 配置接口不接收、保存或返回凭据。查询结果中不出现凭据名称、脱敏占位符、是否已配置或可用性状态。
- 首次初始化和后续补齐只写入参数定义明确允许的非敏感字段。预检查、错误信息、日志及指标不包含凭据。
- 不允许通过任意 JSON、请求头或带认证信息的服务地址间接写入凭据。

Desktop 连接凭据和本机模型凭据的现有管理路径见第 11.5 节。

### 10.3 为什么暂不统一管理模型服务地址？

**当前基线**　Core 没有远程修改模型服务地址的接口。部署方负责配置地址和凭据。本机 Ops 在检查或修改 Generation、Embedding 连接时，[只允许对原地址复用已有凭据](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/ops/model_configuration.py#L584-L645)。

**本次范围与风险**　统一入口不接管地址和凭据。若允许配置管理员直接更改地址，新服务即使拒绝认证，也可能已收到原服务的凭据。

即使不修改地址字段，模型选择也可能改变实际请求目标。例如，[Rerank](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/composition.py#L1945-L1968) 从复用 Generation 改为单独指定模型时，若未配置独立地址，可能从 Generation 的自定义地址转到 Provider 默认地址。[Decision](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/composition.py#L2074-L2096) 同理。

**后续方向**　将来如需跨副本统一模型服务地址，可由部署方将凭据与允许使用它的地址绑定，发送前核对实际请求目标，不匹配时拒绝发送。本次不引入该机制。

---

## 十一、各模块配置管理方案

### 11.1 Server

本章的“建议方式”均描述拟议行为。表中标为动态候选的参数只有在第 14 章的验收完成后才可开放热更新。未接入前保留原有方式。

| 配置组 | 当前方式 | 建议方式 | 必要改造 |
|---|---|---|---|
| 数据库后端、数据目录 | 环境配置 | readonly | 只展示允许公开的信息，不返回连接串和敏感路径 |
| HTTP 监听、UDS | 启动配置 | readonly | 复用部署及本机服务管理 |
| 实例配置标识 `config_id` | 当前无此配置 | 新增部署参数，`readonly` | 启动时读取 `POWERCONTEXT_SERVER_CONFIG_ID`，未指定时使用 `default` |
| 认证模式 | 环境配置 | readonly | 只公开允许查看的模式信息 |
| 日志级别 | 启动加载 | `server`，先按 static 接入 | 待所有负责输出日志的进程具备可靠的调级能力后再评估热更新 |
| 请求并发与容量限制 | 启动加载 | 进程自身的容量限制按 `server` 接入，static | 调整 `max_concurrent_requests` 后，相关进程重启生效 |
| Source 内容限制 | 启动加载 | `global`，static | 保证写入校验与公开限制一致 |
| Dashboard 开关 | 启动配置、本机 Ops | readonly | 保留现有本机服务管理能力 |
| 日志输出、Metrics、Tracing 端点 | 启动配置 | readonly | 统一展示非敏感信息 |

内置 Server 支持 HTTP 和 UDS，HTTPS 由外部代理等设施终止。详见[部署 Server](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/deploy-server.md)。

### 11.2 Runtime

| 配置组 | 当前方式 | 建议方式 | 必要改造 |
|---|---|---|---|
| 全文及向量召回权重 | 启动加载 | `global`，dynamic 候选 | 保留显式请求融合策略，覆盖请求与后台任务两条读取路径 |
| 召回阈值及扩展轮次 | 启动加载 | `global`，dynamic 候选 | 同次请求按一组参数执行，沿用已有约束 |
| 上下文组装限制 | 启动加载 | `global`，dynamic 候选 | 多 Scope 共同遵守整次请求上限 |
| Memory 重排开关 | 启动加载 | static | 校验模型依赖及运行资源 |
| Memory 写入门控 | 启动加载 | static，后续按项开放 | 保证决策及隐私边界一致 |
| Memory、Tag 容量限制 | 启动加载 | static，后续按项开放 | 明确已有数据及新增写入行为 |
| Worker 并发上限 | 按 Family 独立配置，启动加载 | `server`，dynamic 候选 | 仅调整后续派发，保留现有队列和在途任务 |
| Artifact 自动处理周期 | Memory、Topic Memory、Experience 按间隔执行，Profile 使用独立开关、Cron 和时区 | `global`，dynamic 候选 | 复用原有处理能力检查、检查点及 Profile Policy |
| Worker 超时 | 按 Family 独立配置，启动加载 | 拟按 `server` 接入，dynamic 候选 | 接管和重试时不得重置已确定的期限或预算 |
| Dream 预算及处理窗口 | 启动加载 | static，后续按项开放 | 保护已接受任务及持久化预算 |
| 进程内缓存与队列容量、生成模型调用并发 | 启动加载 | `server`，static | 按当前 `config_id` 读取，重启时重新初始化资源 |
| 后台处理模式及能力清单 | 部署及维护配置 | readonly | 复用处理迁移机制 |

**召回与上下文组装**

Atomic Memory 和 Topic Memory 搜索请求显式指定的 `fusion` 完整替代部署共享的默认权重。只有混合检索使用默认权重，`auto` 选中混合检索时也遵循此规则。权重为零只排除对应通道的融合贡献，不能据此判断检索或向量计算已经关闭。

跨 Scope 请求共用一组 `global` 参数，各 Scope 分别校验访问权限。`context_assembly_max_entries` 限制显式组装请求中各 Section 的条数之和。`recall_gate_max_rounds` 限制启用召回门控后可追加的轮数。

参见[召回权重与请求融合规则](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/configuration.md)和[上下文组装及 Scope 引用](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/application.py)。

**Artifact 自动处理**

这些参数决定后台何时自动处理制品。配置版本检查由第 8.3 节单独规定。

- Memory、Topic Memory 和 Experience 沿用各自的间隔。正数表示开启，`null` 表示关闭，`0` 和 `false` 均为非法间隔。示例见第 5.4 节。
- Profile 沿用独立开关、Cron 和时区。只有当 Scope 已有 Profile Policy 且 `generation_enabled=true` 时，才允许对该 Scope 自动发起处理。
- 启用前须具备对应的处理能力和绑定，否则拒绝变更。改变处理能力或绑定关系仍须走维护流程。
- 修改间隔、Cron 或时区后，沿用已有检查点计算下次触发时间。Profile 关闭期间只保存 Cron 和时区，重新开启后按检查点继续。关闭只停止新的自动准入，已接纳任务、重试和显式请求仍按原契约处理。

参见[现有调度参数](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/config.py#L225-L306)、[自动调度及处理能力](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/composition.py)和 [Profile 自动准入要求](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/workflows/use-profiles.md)。

### 11.3 Inference

| 配置组 | 当前方式 | 建议方式 | 必要改造 |
|---|---|---|---|
| Generation、Rerank、Decision 模型选择 | 部署配置，Generation 也可通过本机 Ops 设置 | 拟按 `server` 接入，`static`，通过 Core 修改 | 从配置参数表加载模型标识，调整启动校验顺序 |
| 模型服务地址和认证凭据 | 部署配置，部分支持本机 Ops | 保留原入口，不纳入统一管理 | 沿用现有解析规则，实际请求目标可能随模型选择变化，见第 10.3 节 |
| Embedding Profile | Server 将部署配置或外部注入模型的 Profile 与受管向量库声明核对 | `readonly`，直接展示已有声明 | 连接已初始化的受管向量库时，Server 从声明中读取模型配置 |
| 其他影响向量计算的选项 | 部署及维护配置 | 保留原入口 | 不开放统一修改或热更新 |
| 推理超时、批量大小、请求预算 | 随模型资源初始化 | 可独立管理的项按 `global` 接入，static | 保留 Inference 内部的取值和预算规则。仅接入不会改变模型身份、向量计算结果或已接受任务预算的项 |
| 推理隐私保护策略 | 部署配置 | 暂留原入口 | 在跨组件保护策略能一致生效前不开放修改 |

#### 模型选择与启动校验

**当前基线**　Server 在读取主库前就[校验模型、服务地址和请求头等配置是否配套](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/config.py#L803-L885)。例如，指定 Generation 服务地址时必须同时配置 Generation 模型。Rerank 或 Decision 未单独指定模型时，沿用 Generation 模型。

**本次新增**　拟按 `config_id` 保存 `generation_model`、`rerank_model`、`decision_model` 的完整模型标识，不单独拆出 Provider。未单独指定的 Rerank 或 Decision 保留 `null`，按现有规则复用同一 `config_id` 下的 Generation 模型。

接管后，启动时先合并当前 `config_id` 的模型配置与本机连接配置，再按现有 Inference 规则完整校验。不同标识可以选择不同模型，各副本仍须满足主库登记的处理能力和已有任务约束。部署方无需在环境中重复填写已接管的模型标识。

请求被路由到不同副本或后台处理发生接管时，在现有任务约束允许的范围内，实际使用的模型可能不同。要求使用同一模型的副本应选择同一套实例配置，或为各自的标识设置相同模型。Embedding Profile 仍由受管向量库统一声明。

#### Embedding Profile 的存储与使用

**当前基线**　[受管向量库](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/database-migrations.md#L107)已登记 Profile ID、模型、维度、距离度量和归一化方式。服务地址与凭据不属于 Profile。

**本次新增**　各副本普通启动时直接读取同一份声明，无需在部署环境重复填写这五项。统一入口只读展示整份声明，不允许更换 Embedding 模型或改写其他字段。

**召回权重改变的是检索结果如何排序。Embedding 参数可能改变向量本身。** 召回权重按第 11.2 节处理。已有数据与新配置不兼容时，Server 仍会拒绝启动。向量空间切换和存量数据迁移由独立 RFC 设计。

本次不提供模型迁移、向量重算或凭据管理能力。现有本机模型设置与 Server 启动检查的关系见第 11.5 节。

### 11.4 Gateway

**Gateway 继续独立部署，本次暂缓接入统一配置管理。** 同一 Core 可以服务多个 Gateway。它们可以使用不同的默认 Scope、并发限制和采集开关。没有显式指定 Scope 的请求使用所在 Gateway 的默认 Scope。把这些差异合并为一份 Server 配置可能改变请求归属和采集行为。

~~由 Core 统一提供可管理的 Gateway 参数。~~

| 配置组 | 当前方式 | 建议方式 | 必要改造 |
|---|---|---|---|
| 监听地址及端口 | Gateway 环境配置 | ~~readonly~~ 暂保留原入口 | 保留独立启动能力 |
| Core 连接地址 | Gateway 环境配置 | 保留原入口 | 启动时使用本机部署输入 |
| 默认 Scope | Gateway 环境配置 | ~~static~~ 暂保留原入口 | 保证同次请求 Scope 一致 |
| 请求并发限制 | Gateway 环境配置 | ~~static~~ 暂保留原入口 | 重启时初始化容量限制 |
| 重试次数及相关运行参数 | Gateway 环境配置 | ~~static，后续按项开放~~ 暂保留原入口 | 保持现有重试安全约束 |
| 上下文注入及采集开关 | Gateway 环境配置 | ~~static，后续按项开放~~ 暂保留原入口 | 保持请求处理全过程一致 |

#### Gateway 启动与能力发现

Gateway 在启动时向 Core 查询服务能力。

在要求强制目标绑定的部署中，无法确认必要能力和身份时拒绝启动。其他兼容部署在启动能力发现失败时，模型入口可能暂停服务，直到重新启动并完成发现。

**Core 配置变更对 Gateway 的影响**

Gateway 在启动时获取 Core 的部分能力及容量限制，运行期间不会主动重新发现。涉及这些信息的 Core 配置发生变化后，Gateway 需要重启才能重新获取。

Gateway 独立配置的请求参数仍须满足 Core 当前生效的约束。例如，降低 Core 的上下文组装条数上限后，Gateway 请求的组装条数超过该上限时，Core 将拒绝此次组装请求。

本次不新增 Gateway 配置同步机制。

相关行为见 [Gateway 请求作用域](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/gateway/README.md)、[安装 Gateway](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/install-gateway.md)和[部署 Server](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/deploy-server.md)。

~~建议在现有启动流程中增加 Gateway 共享配置获取步骤。~~

~~Gateway 只读取自身所需的非敏感配置，并使用受限的读取权限。~~

~~首批参数按 `static` 处理，运行中的 Gateway 不轮询配置版本。修改后重启 Gateway，重新从 Core 获取 `gateway` 分类内允许下发的参数。无法获取必要配置时沿用现有启动及就绪约束，不能用旧环境值绕过检查。~~

Gateway 继续使用自身环境配置，不查询统一配置接口，不参与配置导入或版本同步。以下约束始终有效。

- 不直接连接配置数据库。
- 不承担 Core 的策略决策。
- 不通过统一配置接口传输上游凭据。
- 不绕过发送前和释放前的两阶段检查。
- 不因配置更新重新发送执行结果不确定的模型请求。

### 11.5 Desktop 与本机 Ops

#### 当前 Desktop 能做什么

Desktop 已有两条与凭据相关的本机路径，分别服务于客户端连接和受管本机服务。

| 现有操作 | 处理位置 | 边界 |
|---|---|---|
| 修改连接名称、Server 地址或 Bearer Token | Desktop 本地连接和凭据存储 | 仅改变该客户端如何连接 Server |
| 检查生成模型和 Embedding 服务、凭据及返回维度 | 本机 Ops | 检查模型端点，不能据此判断已有数据库兼容 |
| 为受管本机服务填写模型、地址、维度和 API Key | 本机 Ops 和受保护的环境文件 | 候选配置通过预检后，才由服务控制器切换配置，并按操作计划重启 |
| 通过远程 Server 配置接口修改模型凭据 | 无此统一入口 | 本次也不增加该能力 |

#### 为什么能编辑 Embedding 设置，仍可能无法切换

**模型服务可用和数据库接受新配置是两项独立检查。** 假设已有数据库使用模型 A，模型 B 也能返回相同维度的向量。即使端点测试成功，只要模型或 Profile ID 不同，就可能不符合该库保存的向量空间声明。

1. 对受管本机服务，即使没有选择立即重启，Ops 也会在切换配置前使用候选设置检查目标数据库。已有受管库要求 Profile ID、模型、维度、距离和归一化方式匹配。不兼容时拒绝本次变更，原配置保留。
2. 直接修改部署环境也无法绕过数据库约束。Server 启动时仍会检查兼容性，检查不通过会拒绝启动。已有受管无向量库也不能只靠开启 Embedding 获得向量能力。
3. 如果已经切换配置、随后服务启动失败，原有服务控制器在满足恢复条件时尝试恢复旧配置。是否已恢复以本机操作结果为准。

依据见 [Desktop 模型设置](https://github.com/oceanbase/powercontext/pull/3082)、[本机 Ops 预检和服务切换](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/ops/runtime.py)、[本机模型检查](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/ops/model_configuration.py)和[受管数据库的向量兼容性要求](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/database-migrations.md)。

#### 接入统一配置后的分工

- Desktop 与 Dashboard 通过 Core 管理已接入的 Server、Runtime、Inference ~~和 Gateway~~ 共享参数和实例参数。
- 接管后，Desktop 通过 Core 修改指定 `config_id` 的 Generation、Rerank 和 Decision 的模型选择。模型服务地址、凭据、服务端口及启动选项仍由本机入口管理。
- 本机 Ops 目前一并处理模型名称、地址和凭据。接管后，Ops 使用本机服务所选 `config_id` 的模型配置和本机连接配置完成预检，切换或恢复本机环境文件不得覆盖已接管的参数。
- 连接、个人偏好等保存在本机，`desktop` 分类仅预留给共享策略。
- 新部署可用 `config init` 在 `.env` 中设置初始值。接管后，向导或本机工具修改文件不会更新库中的受管参数，后续修改通过 Core 提交。

### 11.6 已有业务配置

以下配置继续使用现有业务管理机制。

| 配置类别 | 管理方式 |
|---|---|
| Prompt | Artifact 及不可变 Revision |
| Profile Policy | Scope 的 Profile Policy 管理接口 |
| 采集目标 | Source 管理接口 |
| Scope 关联与绑定 | 现有 Scope 管理机制 |
| 角色及访问权限 | 现有访问控制体系 |
| Artifact 处理状态 | 现有业务持久化及 Lease 机制 |

统一管理界面可以提供跳转入口和状态摘要，避免重复存储和重复定义生效规则。

相关机制见[管理 Prompt](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/workflows/manage-prompts.md)和[使用 Profile](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/workflows/use-profiles.md)。

---

## 十二、升级、重启与维护迁移

**配置表由 Server 在启动时初始化。** 统一配置管理涉及的数据库迁移只负责创建或变更表结构。Server 每次启动时分别检查 `global` 配置和当前 `config_id` 的 `server` 配置，按第 12.2 节确定是否需要初始化或补齐。无需单独的导入、导出命令或中间文件。

### 12.1 新部署

1. **准备部署配置。** 可继续用 `config init` 离线生成 `.env`，也可以沿用部署环境直接注入的配置。需要独立配置的 Server 在首次启动前分别指定稳定的 `POWERCONTEXT_SERVER_CONFIG_ID`。未指定时共用 `default`。向导无需预先连接数据库。
2. **初始化数据库。** 本地首次启动可初始化空的持久化 SQLite 或嵌入式 SeekDB。OceanBase 沿用显式的 `server db-migrate` 维护流程。新建向量库时，按现有流程校验并登记 Embedding Profile。
3. **初始化配置。** 确认表结构可用后，Server 仅为尚未初始化的共享配置或当前实例配置确定初值。将其与已有记录、部署配置合并，完成启动校验并提交后，再初始化依赖这些参数的组件。
参见[配置向导](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/get-started/configure-server-environment.md)和[数据库初始化与就绪检查](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/database-migrations.md)。

### 12.2 老版本升级

已有数据库需要迁移时，沿用停写和显式升级流程。`server db-migrate` 不写入受管可写参数的初值。从尚未使用统一配置管理的版本升级时，在新版 Server 首次启动前按以下规则准备部署配置。

- **需要保留的实例差异。** 为需要不同参数值的 Server 指定不同且稳定的 `POWERCONTEXT_SERVER_CONFIG_ID`，保留各自原有的显式设置。每个标识首次使用时分别初始化，即使共享配置早已初始化。
- **希望共用的实例配置。** 使用相同标识，或均不指定并使用 `default`。同一标识下的初值以首个成功提交的副本为准。**旧部署的实例参数不同时，若未指定不同标识，系统无法自动保留这些差异。**
- **部署共享参数。** 不同标识也只保留一份。升级前须确定统一取值，并使可能首次初始化共享配置的副本使用该值。如果先提交的副本没有设置该参数，其他副本的显式值不会再写入。

再次升级时，每套已初始化的配置都保留已有记录的值和赋值标记。产品新增的参数和其他缺失记录使用当前版本默认值补齐。产品默认值变化不会自动改写已有记录。若某次升级确需调整存量默认值，须由该版本另行明确参数和作用域，仅调整 `is_explicit=false` 的可写记录，保留显式赋值。

**接管原有配置项时须保留自定义值。** 本 RFC 范围内需要保留原值的参数在统一配置管理首次正式发布时一并接入，随所属配置首次使用而初始化。后续版本若将其他已有参数纳入管理，须在接管前明确兼容策略，不能直接用产品默认值替换原部署的自定义值。

#### Server 每次启动时的处理规则

1. **检查配置。** 连接主库并确认表结构可用后，在同一份数据库快照中读取部署共享配置和当前 `config_id` 的版本记录及受管可写参数记录。查询失败时报告错误，不能将读取失败视为记录不存在。
2. **确定参数值。** 对这两套配置分别应用下表。已有记录的值和赋值标记保持不变。值为 `null` 的记录也属于已有记录。若共享版本记录缺失但库中已有实例配置，报告存储异常并拒绝启动。
3. **校验并提交。** 合并共享配置、当前实例配置和部署配置，按第 7.3 节校验取值与组合约束，完成模型、向量空间和处理所有权等启动检查。校验通过后，在同一事务中提交本次新增的参数、赋值标记和相应版本。遇到并发写入冲突时，重新读取已提交的配置，重新判断仍需写入的记录并校验。校验失败或无法完成写入时不提交本批变更，Server 不进入就绪状态。
4. **初始化组件。** 各进程使用已提交且通过校验的配置初始化相关组件。

| 该套配置的版本记录 | 该套配置的受管可写参数记录 | 处理方式 | 配置版本 |
|---|---|---|---|
| 不存在 | 不存在 | 首次初始化。优先采用本次启动中属于该套配置的显式设置，标为 `is_explicit=true`。未指定的采用当前版本默认值，标为 `is_explicit=false` | 与该套配置的全部初始参数记录一同创建 |
| 不存在 | 已有部分或全部记录 | 报告配置存储异常，拒绝启动，保留已有记录 | 不创建 |
| 已存在 | 不全 | 忽略该套配置对应的部署赋值。仅为缺失项写入当前版本默认值，标为 `is_explicit=false` | 实际补入记录时，整批只推进一次 |
| 已存在 | 齐全 | 直接使用表内值，不写表 | 保持不变 |

启动结果列出选用的 `config_id` 和本次新增记录的参数名、作用域及赋值来源，不输出原始环境或凭据。

#### 首次初始化时的配置来源

| 场景 | 每套配置首次初始化时采用的来源 |
|---|---|
| `server run` | 对适用的参数，启动选项优先于进程环境，进程环境优先于选定的 `.env` |
| 原生个人服务及本机 Ops | 使用服务注册指向的受保护文件，保留文件身份校验，不改写原文件 |
| `db-migrate` | 维护命令的输入仅用于原有维护流程，不作为配置参数表的初值来源 |
| 容器或 Kubernetes 未使用环境文件 | 使用部署系统注入当前 Server 进程的显式配置 |
| ~~Gateway~~ | ~~该进程独立的环境输入~~。~~只导出本次开始由 Core 管理的 Gateway 参数~~ |
| Gateway | ~~Gateway 按独立来源导出。~~ 保持原有独立配置 |
| 应用直接传入的 SDK 配置 | 其他进程无法从部署文件推断，不自动导入 |

首次初始化沿用各启动入口的优先级和兼容名称。向导写入文件、用户手工填写或部署环境注入的值均属于显式设置。某套配置初始化后，这些来源不再为该套配置赋值。`POWERCONTEXT_SERVER_CONFIG_ID` 仍在每次启动时读取。

初始化和补齐配置均不修改原文件。个人服务无需为残留的旧键重新注册。软件升级或其他部署变更涉及的服务注册要求仍按原流程执行。

参见[个人服务注册与更新](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/deploy-server.md)、[本机 Ops 的配置切换](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/local-server-ops.md)及[统一数据库迁移契约](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/rfcs/1771-unified-database-migrations.md)。

#### 首次初始化与后续补齐示例

除特别说明外，下表以参数所属的配置首次初始化为例。

| 场景 | 处理结果 |
|---|---|
| `memory_max_workers` 显式设置为 8 | 为当前 `config_id` 写入 `memory_max_workers=8` |
| 当前实例配置已初始化，`memory_max_workers` 已为 3，启动时指定 `memory_max_workers=8` | 保留 3 和原有赋值标记 |
| 当前实例配置已初始化，`memory_max_workers` 记录缺失，启动时指定 `memory_max_workers=8` | 忽略 8，写入当前版本默认值，`is_explicit=false` |
| 兼容名 `artifact_processing_max_workers`、`artifact_processing_worker_timeout_seconds` | 分别写入当前 `config_id` 的 `topic_memory_max_workers` 和 `topic_memory_worker_timeout_seconds`，不影响其他 Family |
| `memory_schedule_seconds` 或兼容名 `schedule_seconds` 显式设为 60 | 在 `global` 配置中写入 `memory_schedule_seconds=60` |
| 旧 Topic Memory 或 Experience 调度间隔显式设为正数 | 保留对应 Family 的原参数名和间隔 |
| 显式将某个间隔设为原入口可识别的 `null` | 写入 `null`，`is_explicit=true`，关闭对应 Family 的自动调度 |
| 未设置间隔 | 写入默认值 `null`，`is_explicit=false`，对应 Family 的自动调度默认关闭 |
| `profile_schedule_enabled`、`profile_cron` 或 `profile_timezone` 有显式赋值 | 只应用于 `profile`，不影响其他 Family |
| `profile_max_concurrency` 显式设置为 4，与旧默认值相同 | 为当前 `config_id` 写入 `profile_max_workers=4`，`is_explicit=true` |
| 参数所属的配置已初始化，新版本新增一个以前不存在的参数，产品默认值为 1.5 | 写入 1.5，`is_explicit=false` |
| 启动时仅指定 Generation 模型 | 写入 `generation_model` 的完整标识，`rerank_model` 和 `decision_model` 写入默认值 `null`。服务地址和凭据不导入 |
| 已有受管向量库 | 沿用现有 Profile 兼容性检查。不兼容时拒绝启动，不用部署输入覆盖已有声明 |
| 两个副本均未指定 `config_id`，Memory 并发分别为 8 和 3 | 共用 `default`。若指定 3 的副本先成功提交，两个副本均读取 3 |
| 共享配置和 `server-a` 已初始化，`server-b` 首次启动，指定 Memory 并发为 8，并指定不同的召回权重 | 为 `server-b` 写入并发 8。忽略本次指定的共享召回权重，沿用库中权重。`server-a` 不变 |
| 首次初始化时，同一来源中的旧名称与新名称取值冲突 | 沿用启动入口的校验规则，要求先消除歧义 |

现有入口的取值规则见 [Server 启动入口](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/cli.py#L848-L868)、[Server 配置加载](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/configuration.py#L166-L217)、[数据库维护入口](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/server/database_migration.py#L185)、[配置 Server 环境](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/get-started/configure-server-environment.md)和 [Runtime 兼容名称](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/src/powercontext/builtin/runtime/config.py#L125-L151)。

### 12.3 普通重启

每次重启都从部署环境确定 `config_id`。沿用已初始化的标识时，受管可写参数的旧环境变量、文件赋值及兼容名称一律忽略，不校验、不告警。缺失记录只按当前版本默认值补齐。改用从未使用的标识时，按第 12.2 节初始化该标识对应的实例配置，已有共享参数保持不变。

例如，环境里仍有 `POWERCONTEXT_SERVER_RUNTIME_MEMORY_MAX_WORKERS=0`。当前实例配置首次初始化时，0 不符合取值要求，校验失败。该标识的实例配置已初始化后，Server 忽略该环境变量。若表内值为 3，则继续使用 3。若记录缺失，则补入当前版本默认值。

启动时沿用存储就绪、向量空间和处理所有权检查。静态参数从表中读取并用于初始化资源。API 按请求读取动态参数，常驻后台进程按第 8.3 节加载并刷新配置，Worker 在派发时按第 9.3 节取得动态业务参数。

已初始化的受管向量库以库中登记的 Embedding Profile 为准。Server 仍须核对向量索引与声明是否兼容。若由外部注入模型，还须将该模型提供的 Profile 与声明核对。必要声明缺失、无效或兼容性检查失败时拒绝启动。

上述检查无法确认远端服务实际提供的向量空间是否发生变化。部署方仍须保证各副本使用的 Embedding 服务与已有向量空间一致。

~~Gateway 按第 11.4 节从 Core 获取所需设置。~~ Gateway 保持独立启动，不参与 Server 的配置加载流程。

### 12.4 哪些操作仍须走原有维护流程

本节界定统一配置接口能做的事。**迁入旧参数只改变配置保存的位置，不搬迁数据、不改变向量空间，也不转移已接受任务的所有权。** 现有 Server 明确拒绝的变更，统一入口继续拒绝。

| 用户想做的事 | 本次方案的处理 |
|---|---|
| 切换数据库后端或存储位置 | 不通过配置参数表切换或搬运数据。沿用原有部署、备份及恢复流程 |
| 更换 Embedding 模型、Profile 或维度 | 不开放统一写入，保留已有兼容性检查。向量空间切换和存量数据处理由独立 RFC 设计 |
| 后台处理模式在 `global` 与 `dedicated` 之间切换 | 仍按已有要求协调停机并迁移处理状态，不允许两种模式混合滚动运行 |
| 改变 Artifact 处理能力、绑定关系或部署身份 | 遵守原入口的准入和维护限制，不提供绕过限制的配置开关 |

只调整已支持的调度周期、Worker 并发或超时，不改变所有权，无需触发处理模式迁移。

相关依据见[数据库迁移](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/database-migrations.md)、[迁移 Artifact 后台处理状态](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/operate/artifact-processing-migration.md)及[配置向量搜索](https://github.com/oceanbase/powercontext/blob/37b924f22497dceedf228a14e244092ca87b79e5/docs/zh/docs/workflows/configure-vector-search.md)。

---

## 十三、故障处理与配置恢复

首批仅处理能由明确规则判断、且影响配置读写或生效的故障。

| 故障场景 | 处理方式 |
|---|---|
| 参数未接入、不可写、类型或范围不合法、作用域错误 | 拒绝整批提交并指出问题项 |
| 提交后的取值或参数组合违反已有约束 | 直接报告参数、可见的作用域及规则，拒绝整批提交。例如两路召回权重不能同时为零 |
| 保存过程中事务失败 | 参数记录和配置版本一起回退 |
| 提交结果不确定 | 先重新查询指定记录，核实当前值，再决定是否重试 |
| 启动时查询、初始化或补齐配置失败 | 报告错误，Server 不进入就绪状态。再次启动时重新检查版本记录和参数记录 |
| 运行期间缺少必要记录或读取失败 | 报告错误，不以默认值代替。依赖此次读取的请求失败，后台刷新失败按下述规则处理 |
| 运行时发现非法组合 | 依赖该组合的操作报错，不静默改用默认值 |
| 调度刷新失败 | 失败的 Supervisor 仍持有 Lease 时保留上一次可用规则并独立重试。首次加载或接管失败时暂停其新工作 |
| Worker 派发前的业务参数读取失败 | 保留任务并等待重试，不派发缺少必要配置的 Worker |
| 已接入的静态参数导致启动失败 | 停服后通过第 13.2 节的离线入口纠正配置 |

不建设通用冲突推理机制。无法可靠预检的复杂变更继续由原模块处理，已有的存储、模型和处理所有权检查保持有效。

### 13.1 配置回退

需要回退时，针对原配置记录重新设置已知正确的值。该操作按显式赋值处理。

例如，用户将某个参数从 10 修改为 20，随后发现业务表现不符合预期，可以重新将参数设置为 10。

回退时明确指定原参数的作用域。只推进实际发生变更的共享配置或实例配置的版本。

对于静态参数，如果原修改尚未重启生效，将期望值恢复到当前生效值后，待重启状态自动消除。

如果部分副本已经加载新值，则相关副本需要根据参数生效方式完成回退。

### 13.2 启动失败恢复

当已接入的静态参数导致 Server 无法启动时，管理员停服后可通过拟议的离线 CLI 维护入口查看配置，使用 `config set` 恢复已知正确值。恢复实例参数时须指定对应的 `config_id`。修正后重新校验并启动。

离线入口沿用现有停服维护的本机及数据库操作权限，使用与在线变更相同的参数校验和版本推进规则。存储未就绪或向量空间不兼容时仍按原维护要求处理。恢复配置不得改写已有业务数据。

本次不建设独立的应急诊断模式。后续确有需求时再单独设计。

---

## 十四、落地计划

四个里程碑按开发依赖排序，可以在同一版本中交付。**首个正式发布统一配置管理的版本须为本 RFC 接管的全部可写参数保留原部署值。共享参数在共享配置首次初始化时写入，实例参数在各 `config_id` 首次初始化时写入。** 每个参数在读取、写入、升级和生效路径具备后才移交管理权。模型选择和 Worker 超时的实例级接入须先通过下述兼容性验证，未通过时沿用原入口。热更新能力可以分阶段交付，已接管但尚未通过热更新验收的参数先按 `static` 管理。

### 里程碑一　统一参数定义与运行态查询

建立完整的参数管理基础。

**交付内容**

- 由产品代码维护的统一参数定义。
- 参数名称、分类、作用域和修改级别规范。
- 运行态配置查询。
- 参数来源及默认值展示。
- 从参数目录、查询、预检查及错误信息中排除凭据。
- CLI 及 Dashboard 只读查询能力。

**验收标准**

用户可以通过统一入口了解当前运行配置、参数含义、配置来源以及修改方式。

验证只具备观察权限、只具备管理权限和同时具备两者的访问结果。未取得运行证据的状态返回未知。现有服务配置行为保持兼容。

### 里程碑二　统一存储与配置修改

建立完整的参数持久化和修改能力。

**交付内容**

- 配置参数表与配置版本表。
- 配置查询和批量修改。
- 作用域校验和按对象独立读写。
- 预检查、批量事务及配置版本推进。
- Server 启动时选择 `config_id`，分别检查共享配置和所选实例配置。仅在各自首次初始化时读取对应的显式设置。
- 多副本并发初始化或补齐时保护已有记录，按实际写入结果分别更新共享版本及实例版本。
- 静态参数待重启状态。
- 启动失败后的配置恢复入口。

**验收标准**

在持久化 SQLite、embedded SeekDB 和 OceanBase 上验证精确查询、按参数名跨实例查询、批量写入、不同标识之间的配置隔离及普通重启。验证非法组合整批拒绝、管理员修改同一记录时以最后一次成功提交为准、Server 身份轮换后配置仍可读取。

- 验证可直接使用向导生成的 `.env` 和原生服务的受保护文件，原文件保持不变。无环境文件时验证部署注入的显式配置。
- 验证数据库迁移不写入初值。新部署和老版本首次接入时，每套配置的全部初值与相应版本记录一同提交。无显式输入时完整写入默认值。核对标识、参数名、作用域及赋值来源。凭据不进入配置参数表、迁移计划或启动结果。
- 验证两种异常都会使 Server 拒绝启动且保留已有记录。一是本次要加载的配置已有受管可写参数却缺少对应版本记录，二是已有实例配置却缺少共享版本记录。
- 验证第 5.3 节的示例。仅修改 `server-a` 的 `memory_max_workers`，`server-b` 的同名参数和 `server-a` 的 `profile_max_workers` 保持原值。验证第 12.2 节的兼容名称只映射到对应的正式参数名。
- 验证每个 `global` 参数全库只有一条记录，不能指定 `config_id`。修改 `server` 参数时，拒绝缺少标识或标识尚未初始化的请求。拒绝修改参数的作用域。
- 验证第 5.4 节的同值赋值示例。首次显式设置与默认值相同的值要推进版本，重复提交不推进。重启后仍能区分默认赋值和显式赋值。升级时保留已有显式赋值。
- 验证每套配置初始化后，新增参数和其他缺失项只使用当前版本默认值补齐。受管可写参数对应的环境变量、文件赋值及兼容名称即使取值非法也应静默忽略。已有记录（包括值为 `null` 的记录）保持不变。记录齐全时版本不变。
- 验证多个 `all` 副本同时启动。相同标识（包括未指定时的 `default`）只初始化一套实例配置。不同标识各自保留显式值，共享配置只初始化一次。后启动的新标识仍能使用本机显式值，已初始化的标识重启或更换宿主后仍使用库中值。
- 验证跨标识批量修改的原子性和各自的版本推进。切换标识不复制、删除或改写原配置。经由使用其他标识的 API 副本查询和修改时，仍按管理请求指定的标识操作。并发补齐同一条缺失记录时只新增一次，不重复推进版本。事务失败不留下部分写入，重启可重试。运行期间发现缺失记录时报错，不自动补写。
- 验证并发修改后两项召回权重不会同时为零。请求和任务每次只能读到一组完整的已提交值。验证保存回执与第 8.4 节的运行信息查询互相独立。

### 里程碑三　核心参数热更新

优先支持收益较高、影响边界清晰的运行参数。

**首批建议覆盖的参数**

- `global` 作用域的全文及向量召回权重、召回阈值和扩展轮次。
- `global` 作用域的上下文组装限制。
- 按 `config_id` 独立设置的 Worker 并发和超时，各 Family 沿用现有参数名。超时接入前须验证重试和跨标识接管不改变已有任务期限或剩余预算。
- Memory、Topic Memory 和 Experience 的调度间隔，以及 Profile 的调度开关、Cron 和时区。

同时完成请求内一致性、后台版本轮询、Worker 派发和失败恢复。日志级别须先验证各相关进程都能可靠调整，再纳入动态范围。

**验收标准**

动态参数修改后无需重启即可生效。重点验证以下场景。

- 拒绝 Scope 级召回权重和上下文组装上限。多 Scope 请求遵循同一组全局限制。显式 `fusion` 优先，单通道行为不变。
- 在途请求和 Worker 保留原值，新请求及新派发的真实 Worker 使用最新适用的动态业务参数。配置读取失败不丢任务、不重置预算。
- 验证按秒调度的 Family 通过正数和 `null` 启停，关闭后配置记录仍然存在。Profile 的开关仅影响 Profile，自动准入仍受 Scope Policy 约束。
- 验证空闲轮询时每个后台进程一次查询只读取共享版本和所选实例版本。其他标识单独变化不触发刷新。验证后台处理的 `global` 模式整组切换、`dedicated` 模式独立重试，以及版本不再变化时的失败恢复。
- 使用 OceanBase 验证 API 与后台分离部署和多个 `all` 副本部署。跨标识接管后按接管者的并发上限派发，保留 Lease 约束、已接受任务及持久化进度。

### 里程碑四　~~Gateway、~~ Desktop 与推理参数接入

**交付内容**

- ~~Gateway 在启动时通过 Core 获取已接入的共享静态参数。~~
- Desktop 和 Dashboard 使用同一套配置查询与修改能力，保留原有本机 Ops 管理路径。
- 在首次正式发布前验证 Generation、Rerank 和 Decision 按实例选择模型的兼容性，通过后按 `static` 接入。支持只读查询 Embedding Profile，并在普通启动时复用已有声明。
- 逐项接入独立的推理超时、批量和预算参数。本次不接管模型服务地址和凭据，不迁移向量空间，不在运行中替换模型资源。

**验收标准**

- 使用真实 Core 和对应宿主验证同一标识的副本分别重启后采用新模型，其他标识不受影响。Worker 使用派发进程已加载的模型，接管后仍遵守任务已固定的输入。覆盖 Rerank 和 Decision 单独指定及复用同一标识下 Generation 的情况。
- 验证部署环境仅提供模型连接信息时，Server 能合并当前 `config_id` 的模型配置并完成校验。本机 Ops 预检和配置切换不得覆盖已接管参数。
- 验证从尚未使用统一配置管理的版本升级时，按不同 `config_id` 分别保留原部署显式设置的模型标识。未显式声明处理能力时，Server 使用这些模型设置推断处理能力并核对库中声明，校验失败不提交初值。
- 验证统一入口只读展示已有 Embedding Profile。本机 Ops 在切换前拒绝不兼容的变更。向量索引或外部注入模型与声明不兼容时，Server 拒绝启动。

~~验证 Gateway 缺少必要配置时的行为和两阶段检查。~~

---

## 十五、设计取舍

本方案借鉴 OceanBase 参数管理中参数定义、持久化配置和实际生效值相互分离的设计思想，并结合 PowerContext 当前的部署形态进行简化。

| 设计事项 | 本方案选择 | 考虑因素 |
|---|---|---|
| 配置存储 | 每个受管主库一套共享配置，每个 `config_id` 一套实例配置，各有一条版本记录 | 复用两张表，独立判断初始化与变更 |
| 参数分类 | 单列 `section` | 降低管理和查询复杂度 |
| 参数名称 | 全局唯一、扁平命名，各 Family 沿用独立参数名 | 可直接按现有名称查询，省去单独的 Family 标识 |
| 作用域 | 每个可写参数固定为 `global` 或 `server`，后者按 `config_id` 区分 | 无需继承或判断覆盖优先级。将来若需按 Scope 赋值，再评估存储结构 |
| 实例独立配置 | 部署方指定稳定的 `config_id`，省略时共用 `default` | 支持单独配置和同组共享。升级前需为不同的实例配置分配标识 |
| 配置读取 | API 按请求读表，后台按版本刷新调度规则，按派发读取必要的动态业务参数 | 共用版本查询，各 Supervisor 独立确认，Worker 不轮询 |
| 配置历史 | 暂不提供独立历史表 | 控制存储及恢复机制复杂度 |
| 敏感凭据 | 完全排除在统一管理之外 | 复用现有部署及本机凭据路径 |
| 热更新 | 按参数逐项开放 | 控制资源生命周期及业务风险 |
| 业务配置 | 复用已有业务管理机制 | 保持已有版本与权限契约 |

### 15.1 后台为什么保留配置版本表

配置变更频率低，后台调度进程却需要持续检查。以一个进程负责 24 条调度记录、每 5 秒检查一次、一天检测到一次与该进程有关的变更且只需一次额外查询即可完成刷新为例。下表只比较周期检查和调度规则刷新，不含启动、接管、故障重试或实际派发时读取业务参数的开销。

| 方案 | 无变更时每轮读取 | 每日查询次数 | 每日返回的记录 |
|---|---|---:|---|
| A，先查 `pc_config_head` | 1 条共享版本和 1 条实例版本 | 17,281 | 34,560 条版本记录，另读 24 条调度记录 |
| B，直接查调度参数 | 24 条调度记录 | 17,280 | 414,720 条调度记录 |

**采用方案 A。** 两条版本记录一次查回，两种方案的日常查询频率相同。A 减少平时返回和解析的数据，代价是每次检测到相关版本变化时多读一次，并在写入事务内维护版本。记录数差异不能直接换算成延迟改善。

本地曾用持久化数据库和模拟配置表对比两种读取方式。**当时方案 A 每轮只读一条版本记录，以下耗时不代表本方案读取两条版本记录的实际表现。** 库中有 10 万条无关的 Scope 记录和 24 条调度参数。写入后关闭并重开数据库，启用正常缓存。每种方案使用 4 个错峰任务，每隔 5 秒查询一次，每个后端每种方案共采集 48 个样本。

| 配置未变化时的单次读取 | A 中位耗时 | B 中位耗时 |
|---|---:|---:|
| 持久化 SQLite | 2.85 毫秒 | 3.37 毫秒 |
| embedded SeekDB | 5.19 毫秒 | 6.22 毫秒 |

两种后端上，A 的中位耗时均低于 B，但尾延迟没有一致优势。例如 SQLite 的 P95，A 为 11.37 毫秒，B 为 9.29 毫秒。这组小样本只用于解释取舍，未覆盖冷缓存、真实 OceanBase 集群或线上并发负载。实际开销还要结合部署时的连接和存储条件验证。 测试针对模拟表，未对本方案的三列唯一键重新计时。

### 15.2 API 为什么直接查表

API 只在业务操作需要动态参数时批量读取，成本随实际使用这些参数的请求量变化。直接读取便于让提交后的新请求得到一致结果，省去进程内缓存失效和多副本同步。代价是依赖数据库可用性。若实际部署中出现明显开销，再依据测量结果评估缓存。

---

## 十六、总结

PowerContext 的统一配置管理最终形成三条清晰的管理路径。

**部署配置由环境管理。**

数据库连接、监听、进程角色、实例配置标识 `config_id`、敏感凭据及需要维护迁移的配置，继续通过受保护的部署环境和维护流程管理。Gateway 的独立配置保持原有管理方式。

**系统运行参数由配置参数表管理。**

所有完成接入的可管理参数采用统一命名和统一修改入口，按参数定义的作用域独立取值。`global` 参数由整个部署共享，`server` 参数按 `config_id` 独立取值，不引入继承。保存时确认提交结果，查询指定参数时核实运行情况。支持热更新的参数在线生效，静态参数修改后由相关进程重启加载。

**业务配置由所属业务模块管理。**

Prompt、Profile Policy、采集目标及访问控制等继续沿用现有持久化、权限及版本机制。

每个受管 Server 主库只新增两张配置表。API 按请求读取参数。每个后台进程一次查回共享版本和自身的实例版本，各 Supervisor 独立应用规则。新 Worker 在派发时取得本次所需的业务参数。召回权重仅允许在 `global` 作用域设置，模型和向量空间变更继续服从原有兼容性约束。
