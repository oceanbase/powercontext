---
title: "GitHub CI 设计与运行"
description: "GitHub CI 如何选择检查、分配 runner、复用依赖，并验证当前变更。"
---

# GitHub CI 设计与运行

CI 的目标是让每次变更获得必要的验证，避免重复和过时的工作，并充分使用可用 runner 资源。上游主分支为 `master`，主干自动验证只监听该分支。工作流、路径归属与终态要求均随代码审查，发布验收独立保留。

## 新增或修改 CI 任务

从经过校验的 [CI 示例](https://github.com/oceanbase/powercontext/tree/master/.github/ci-examples)开始。示例使用仓库已有的 helper，中英文指南引用同一份文件。这些文件放在 `.github/workflows` 之外，不会调度任务。每份都是完整的手动触发示例；自动验证应接入 `Main` 和已有的范围选择，不要另加一套 PR 触发入口。

| 示例 | Runner 和依赖配置 |
| --- | --- |
| [Python 回归](https://github.com/oceanbase/powercontext/blob/master/.github/ci-examples/python.yml) | 内部 Python 池；`setup-python-env` 通过共享镜像安装锁定依赖，并在测试前保存下载缓存 |
| [Node 回归](https://github.com/oceanbase/powercontext/blob/master/.github/ci-examples/node.yml) | 内部 standard 池；使用 `setup-mise`、`cache-pnpm` 和共享 Node 安装器，安装完成后显式保存缓存 |
| [复用 Rust 工作流](https://github.com/oceanbase/powercontext/blob/master/.github/ci-examples/rust.yml) | 调用 Gateway 工作流，由它选择内部 runner、安装固定工具链、恢复和保存 Cargo 缓存，并执行构建与测试 |
| [原生平台矩阵](https://github.com/oceanbase/powercontext/blob/master/.github/ci-examples/cross-platform.yml) | 显式列出内部 Linux 项和原生 macOS/Windows 项，共用 Python setup，并按平台保留诊断信息 |

根据下方表格选择资源池，再按工作负载调整测试命令和依赖输入。保留完整的 setup、安装和保存步骤：即使缓存命中，也要实际安装依赖并执行测试。Rust 示例展示如何复用已有验收工作流；新增 Gateway 用例时，扩展该工作流中的检查。新增 Rust job 时，依次使用 `setup-rust-toolchain`、`setup-rust-cache` 和 `setup-cargo-mirror`，构建后保存 Cargo 快照。工具链 setup 会核对所需组件是否已安装；选定的 Cargo 镜像配置供后续 Cargo 子进程使用，并保留已有自定义配置。官方回退只用于依赖下载，不重跑失败测试。Cargo 缓存快照本身不会重定向新的下载路径，此类路径应按下方缓存说明单独验证。

内部缓存和镜像配置由 runner 提供。贡献者，包括 fork PR 作者，无需在 job 中填写服务地址或基础设施凭据。新依赖版本必须能在缓存未命中时正常安装，不要给每个 job 增加人工预热。被测行为是冷安装或首次启动时，要保留这些测试的冷启动语义。新增下载源或客户端时，对照[自动下载覆盖范围](#automatic-download-coverage)，该节也说明了如何申请基础设施支持。

检查实际执行任务的 `runs-on`、每个矩阵结果，以及被调用工作流的 runner 输入。选择器或调用方使用内部 runner，不代表后续任务也在内部。动态矩阵来源必须纳入 runner 校验，不能因为新表达式或生成器的结果无法确定就直接放行。使用外部 Linux runner 的例外，需要在 [runner 策略](https://github.com/oceanbase/powercontext/blob/master/.github/ci-runners.toml)中注明具体 job/target、所需能力和验证依据。

手动选择 runner 的输入应使用有限的 `choice` 或布尔值；任意文本输入无法确定任务最终在哪里运行。这只适用于选择 runner 的输入，不限制普通测试参数。

编辑时先运行专项检查：

```bash
make ci-runners-check
make ci-paths-check
```

`make check`、`make check-quality` 和 `CI preflight` 都包含这两项检查。`ci-runners-check` 校验实际工作流和共用示例，并指出需要处理的工作流、job 和 runner。`ci-paths-check` 校验仓库内所有受 Git 跟踪的文件都在 `.github/ci-paths.toml` 中具有显式归属声明，防止新增文件静默回退到全量升级。按照对应示例修正路由或补齐路径归属后，再运行受影响的测试。请求合并前，查看当前提交实际选中的任务；任务被跳过不能证明它的 runner 或依赖配置可用。

## 入口和执行顺序

面向 `master` 的普通 PR 和 `master` push 只启动 `Main`。其中 `CI preflight` 任务只检出一次仓库，在同一 runner 上分别执行范围检测、许可证检查、升级政策与持久化摘要验证、其余质量检查和 API 合约检查，再将完整变更范围传给现有可复用工作流。被调用工作流复用结果，不再分别分配 runner 检测变更；直接手动运行子工作流时仍自行检测范围。Desktop 的 `codex/desktop-preview` 分支和各工作流手动诊断入口仍可独立运行。

Preflight 和 Docker 镜像构建使用 blobless checkout 保留全部提交和 tag：当前文件完整检出，历史文件内容在检查需要时再获取。历史依赖读取失败时，应选择当前事件允许的全部 CI 范围，不能将失败当成空依赖声明。迁移基线所需内容无法取得时，检查仍会失败。依赖缓存本身不缓存 Git 历史传输。

```mermaid
flowchart TD
  E[PR / 主干 push / 每日 / 手动] --> Q[CI preflight: 范围、许可证、质量和 API 合约]
  Q --> T[选中的 Python 测试]
  Q --> W[选中的网站与文档检查]
  T --> H[选中的后端、升级、平台和宿主验收]
  H --> U[Upgrade release gate]
  Q --> R[CI result]
  T --> R
  W --> R
  H --> R
  U --> R
```

前置检查失败后，不展开后续测试和重型任务；Python 测试失败后，不展开依赖它们的后端、升级、平台和宿主任务。网站和文档检查可以在前置检查成功后与 Python 测试并行。失败保留在最终状态中，不因跳过后续任务而变绿。前置检查合并为一个任务，每次常规验证减少两次 runner 分配，许可证和质量检查之间也无需再次排队；每项检查仍有独立的步骤结果和日志。

草稿 PR 不分配自动 CI runner。标记为 ready 时验证完整 PR；转回 draft 会取消旧运行。每个 PR 只保留最新一次自动运行。定时、push、手动入口使用不同的并发组，避免手动诊断取消主干或每日验证。并发组中的取消机制用于淘汰同一变更的旧运行，不作为跨 PR 的资源队列。

## Runner 选择与共用配置

本仓库的 Linux 任务默认使用已有内部 runner，包括从 fork 向本仓库提交的 PR CI。计算、构建、浏览器测试和服务测试都遵循这一规则。fork PR 无法获取仓库 secrets，不是将 Linux 检查移出内部资源池的理由；应复用 runner 提供的配置和共用 setup。独立 fork 仓库无法访问本组织 runner 时，仍可保留已有的 hosted fallback。

| 工作负载 | Runner 选择 |
| --- | --- |
| 轻量质量检查和集成检查 | `powercontext-ci-light` |
| Python 单元测试和 E2E 回归 | `powercontext-ci-python` |
| 较重的 Linux 构建、浏览器测试、服务和数据库验收 | `powercontext-ci-standard`；根据实测需求在已有资源池之间选择 |
| 必须使用原生 macOS 或 Windows 的测试、构建 | 常规 macOS arm64 CI 任务使用 `powercontext-ci-macos-arm64`；macOS Intel、Windows 及发布资格验证保留对应的 GitHub 托管平台 |
| 验收 GitHub 托管环境本身，或已验证内部环境不支持的 Linux 能力 | 记录所需能力和验证依据，作为使用 hosted runner 的例外 |

内部 Linux 资源池可按需求扩容，并统一复用缓存和镜像，减少托管并发额度和重复外网下载对吞吐的影响。浏览器和服务测试本身不要求 GitHub 托管环境，而 macOS/Windows 原生行为需要在对应 OS 验证。

已有的 `ubuntu-*` 配置是历史状态，不是例外理由。仍使用 hosted 标签、却没有记录具体平台要求的 Linux 任务属于迁移缺口。`knowledge-base` 使用内部 standard 池，并通过共享缓存 helper 恢复 Python、npm 和浏览器下载；每个新 runner 仍会检查并安装浏览器系统依赖。托管资源候选构建的 `linux-x86_64` 目标也使用内部 standard 池，`macos-arm64` 目标使用 `powercontext-ci-macos-arm64`，Windows 和 `macos-x86_64` 目标保留原有托管 runner。Ubuntu 软件包使用阿里云镜像，保留原有 Ubuntu 签名密钥、发行版和组件；依赖安装失败时恢复官方源重试。也要检查可复用工作流内部的 `runs-on`：`workflow_call` 不会继承调用方的 runner，只有被调用工作流明确声明时，才能使用对应的 runner 输入。OS 矩阵只调整 Linux 项，保留原生 macOS/Windows 项。

复用 `setup-python-env`、`setup-uv`、`cache-npm`、`cache-pnpm` 等共用 action，以及完整的恢复、安装和保存步骤。只改标签或单独调用 `setup-uv`、缓存 helper，不会包装后续安装命令：普通 Python 安装使用 `setup-python-env`，npm/pnpm 安装使用 `PC_CI_NODE_INSTALLER` 提供的安装器。保留共用的 Python 阿里云镜像、npm/pnpm npmmirror 镜像、镜像直连、内部缓存和官方源回退，不改变锁定版本和哈希。Pod 也会将原始命令和安装后脚本中的受支持下载接入下述透明下载缓存。helper 仍负责安装、重试或回退及快照行为；网络缓存不会替代这些步骤，也不覆盖任意 URL。

Ubuntu 构建依赖使用 `install-ubuntu-packages`。它将 archive 和 security 仓库接到已配置的软件包缓存；未配置缓存时使用阿里云镜像，同时保留 suite、component、签名密钥、软件包版本和无关仓库。安装结束后恢复原有源和代理配置；镜像安装失败时，使用原有源重试。

固定版本的工具链和组件使用 `setup-rust-toolchain`，Cargo 缓存恢复后使用 `setup-cargo-mirror`。Cargo helper 让后续构建子进程沿用选定的 registry，保留现有自定义配置，镜像失败时只对依赖下载使用官方源回退。

Docker 构建使用 `setup-buildx`。helper 复用 runner 提供的配置；内部基础设施还会自动准备标准 `docker-container` BuildKit builder，包括 registry mirror 和受支持 `RUN` 下载所需的证书信任。只传 Dockerfile 代理参数不等于完成这套接入。显式指定的自定义镜像或 runtime 配置会保留，需要单独验证。镜像工作流按架构将构建层存入已有内部 S3 缓存；未配置该服务时，不使用持久构建层缓存。构建层缓存、已有的镜像存储 registry 和公共 Docker Hub 按需回源缓存是不同的存储。

新提交或新依赖版本在缓存未命中时也必须正常启动，不应给每个 job 增加人工预热。冷安装和首次启动验收要保留冷启动语义，不能用已缓存的工具或无关依赖绕过被测行为。已有 helper 的细节见下方依赖缓存存储章节。

<a id="automatic-download-coverage"></a>

### 自动下载覆盖范围

内部 `light`、`python`、`standard` 三个池提供 Pod 级 HTTP(S) 出口路由。任务保留正常的固定版本下载地址和命令，由基础设施选择共享存储、受支持的国内镜像或出口代理。受支持的客户端即使不使用代理环境变量，也能通过透明路由接入。缓存按 HTTP 主机、路径和请求语义识别，不仅凭文件扩展名或 TCP 流量特征判断。请求能访问外网，不代表已经命中缓存。

这套能力覆盖 runner 进程、通过配套 daemon/socket 创建的一次性 Docker 容器，以及使用 `docker-container` driver 的标准 OCI BuildKit `RUN` 步骤。基础设施提供标准证书信任和默认镜像配置，受支持的路径不需要 job 自建代理、安装 CA 或预热。BuildKit 的信任材料在执行时挂载，不写入镜像层。保留共用 setup helper 和已有网络、信任配置。独立的内层 Docker daemon、远程 builder、自定义 runtime 或 truststore、证书固定，以及 BuildKit `RUN` 内的 JVM，需要单独接入，不能默认继承这些能力。产出镜像时使用 BuildKit：对注入过信任材料的执行容器运行 `docker commit`，可能将运行时信任文件带入镜像。

下表列出支持的 URL 类型，不表示对应主机上的所有请求都缓存：

| 下载内容 | 自动处理方式 |
| --- | --- |
| `files.pythonhosted.org/packages/` 及受支持阿里云路径中的 PyPI 文件；PyPI simple 索引 | 包文件缓存，优先直连阿里云并保留官方回退；索引按选定源重新校验。 |
| `registry.npmjs.org` / `registry.npmmirror.com` 的 npm/pnpm tarball 和包元数据 | tarball 优先直连 npmmirror 并保留官方回退；元数据按选定源重新校验。不缓存任意 registry API。 |
| Cargo `.crate` 文件、crates.io sparse 索引及 Rust 分发归档 | crate 文件和固定日期或版本的 Rust 归档优先直连 rsproxy，并保留官方回退。sparse 索引和可变 channel 元数据重新校验；不默认覆盖自定义 registry。 |
| Debian/Ubuntu 官方 archive、security 路径及受支持的阿里云对应路径 | `pool/` 包文件和 `by-hash/` 对象优先通过阿里云缓存并保留官方回退；发行版索引重新校验。第三方 APT 仓库需要单独支持。 |
| 固定日期的 Python standalone 发行物；Node 精确版本归档及校验和、签名文件 | 通过对应的 npmmirror 二进制镜像缓存，保留官方回退。Node 版本索引和 `latest*` 路径重新校验。 |
| Playwright 编号浏览器或工具构建 ZIP；Chrome for Testing 固定版本 ZIP | 缓存受支持的 Playwright CDN 路径，包括 `builds/cft/`，以及 Google 的 `chrome-for-testing-public/` bucket。其他 Google bucket 和任意浏览器地址不在覆盖范围内。 |
| `download.docker.com/linux/static/` 的 Docker CLI 静态归档 | 固定版本归档从官方源下载并缓存；`docker-latest` 路径重新校验。 |
| GitHub/codeload 中以完整 40 位提交 SHA 定位的源码归档 | 按需缓存；匹配的 tar 归档复用 Action 归档服务。ZIP 等其他表示保留独立标识。不缓存 Git clone/fetch 或 GitHub API 调用。 |
| GitHub tag/branch 源码归档及 release 下载、asset 地址 | 重新校验原始源；仅有 release tag 不能证明内容不可变。 |
| 通过配套 Docker/BuildKit mirror 进行的匿名公共 Docker Hub pull | 缓存并校验 manifest/blob 摘要，tag 重新校验。私有 pull、其他 registry 和 worker 的 kubelet/containerd 镜像拉取不在这套自动 mirror 覆盖范围内。 |

对可缓存的同一不可变对象及相同响应表示，并发冷请求共用一次成功填充；对象保留期间，后续任务和 Pod 直接复用。受支持的新版本或新提交会按需填充。不同响应表示、失败或未完成的填充、对象删除，以及不允许共享的响应，可能需要再次回源。可变索引、tag 和 channel 会重新校验，确保仍能发现更新。元数据保留调用者选定的源，不会悄悄把官方索引替换成另一份镜像索引。版本、哈希、软件包签名和客户端校验保持不变。

这是下载缓存，与依赖快照、已安装环境和构建层缓存分开。未知主机或路径、Go module 和 Maven 下载、带认证或 Cookie 的请求、Git 传输、GitHub artifact 及普通 API 流量，不保证自动对象缓存。UDP、QUIC 或 HTTP/3 能连通，也不代表存在 HTTP 对象缓存。原生 macOS/Windows 和其他 GitHub 托管任务沿用原有配置。

新增 CI 时：

1. 选择已有内部池，复制对应示例的共用 setup、安装和保存步骤。保留固定版本及完整性校验，对上述受支持路径使用正常下载命令。工作流不需要服务地址、基础设施凭据或人工预热。
2. 确认每项下载发生在 runner、Docker 容器还是 BuildKit `RUN` 中。保留配套 daemon/socket、标准信任和镜像配置。软件包源受支持，不代表新的自定义客户端或 builder 也已覆盖。
3. 新增下载路径时，在全新内部 runner 中验证未缓存的版本或提交，再从另一个 runner 复用。能读取响应头时，`X-CI-Cache` 会报告 `miss`、`coalesced`、`hit`、`revalidated`、`bypass` 或 `fallback`；同时保留实际安装和哈希校验结果。工具不显示这些响应头时，请基础设施维护者确认路径。下载命中不能跳过冷安装或首次启动测试中的实际安装。
4. 下载源、URL 形式、协议或客户端不在支持列表内，或者无法确认是否覆盖时，**在 PR 中提及 @frf12，或开 issue 并提及 @frf12**。提供不含凭据或签名查询参数的公开源地址、固定版本及哈希、下载命令、runner 池、执行环境，以及相关 job 或日志链接，由基础设施维护者统一增加支持并验证。不要用 job 自建代理或预热步骤、关闭 TLS 校验、迁往外部 Linux runner，或增加任意并发限制来绕过缺口。

<a id="hosted-linux-exceptions"></a>

### 外部 Linux runner 例外

[`.github/ci-runners.toml`](https://github.com/oceanbase/powercontext/blob/master/.github/ci-runners.toml) 记录具体的外部 job，涉及矩阵时还指定 target。当前例外对应以下能力边界：

| Job 或 target | 所需能力 |
| --- | --- |
| `release.yml` / `npm-publish` | [npm trusted publishing](https://docs.npmjs.com/trusted-publishers/) 支持指定的托管 runner，不支持自建 runner。这个例外仅适用于 npm 发布，不包含构建或其他发布任务。 |
| `gateway-distribution.yml` / `native` / `aarch64-unknown-linux-gnu` | 任务要原生执行 ARM64 发行物并验证其 glibc 基线。内部资源池当前提供 x86-64 节点，交叉编译不能代替 ARM64 执行验收。 |
| `build-docker.yml` / `build` / `arm64` | 在原生 ARM64 上执行内嵌 SeekDB 启动、HTTP 写入和卷持久化验收；当前内部资源池提供 x86-64 worker。 |
| `native-service.yml` / `linux-systemd-user` | [原生生命周期验收](https://github.com/oceanbase/powercontext/blob/master/tests/native/test_personal_service_lifecycle.py) 使用 logind、`loginctl` linger 和系统总线。Runner Pod 没有作为 PID 1 的 systemd，也没有系统总线。候选构建 helper 提供的是用于 bundle 验收的用户总线，不包含这套宿主会话生命周期。 |

例外不扩展到同一文件中的其他 job 或 target。内部环境具备所需能力后，应在那里通过真实验收，并移除对应例外。普通发布任务不会仅因属于发布工作流就必须使用外部 runner。

## 验证层级

| 入口或输入 | Python 验证 | 其他验收 |
| --- | --- | --- |
| 普通 ready PR | 3.11/3.14 单元测试，3.12 E2E，共 3 个组合、4 个任务 | 运行选中的 SQLite、安装角色、平台和宿主验收；seekDB/OceanBase 延后至夜间，托管 macOS 任务仅在直接涉及原生 macOS 输入时运行 |
| PR 修改依赖、共享夹具、CI 策略，或出现未分类文件 | 3.11–3.14 × unit/E2E，共 8 个组合、12 个任务 | 在数据库仅运行 SQLite 的策略内，保守选择相关范围或全部范围；未分类路径或缺失可信基线也会启用托管 macOS 任务 |
| 已带 `ci:full` 标签的 PR 更新或重新打开 | 8 个组合、12 个任务 | 包含托管 macOS 任务在内的完整 PR 变更范围，数据库仍仅运行 SQLite |
| `master` push | 8 个组合、12 个任务 | 从成功主干基线选择；数据库仍仅运行 SQLite，托管 macOS 任务仅在直接涉及原生 macOS 输入或出现未分类路径时运行 |
| 每日 UTC 18:00（北京时间次日 02:00） | 8 个组合、12 个任务 | 完整 SQLite、seekDB、OceanBase 和托管 macOS 验收，包含 schema 采集和短锁探针 |
| 手动运行 Main | 8 个组合、12 个任务 | 包含原生数据库和托管 macOS 任务的全量范围；升级默认 `full`，可选专门诊断子集 |
| 正式发布 | 独立的安装包与发布验收 | 完整升级证据、汇总与发布字节绑定；不受 PR 路径跳过影响 |

普通 PR 的 Python 测试组合数由 8 降至 3，减少 62.5%。这是组合数量的变化，不是已经测得的 runner 分钟或等待时间降幅。依赖和 CI 策略变更保持全矩阵，因此修改 CI 的 PR 本身可能仍运行 8 个组合。

每个 Linux E2E 组合运行两个任务，按各测试 ID 的稳定摘要分片。两个分片互不重叠，合并后覆盖完整的并行 E2E 测试集。第一个分片还运行串行 ZCode 验收，每个 Python 版本仅执行一次。单元测试仍为每个 Python 版本一个任务，因此普通层级运行 4 个任务，全量层级运行 12 个任务。Main 当前为单元测试任务设置 75 分钟、E2E 任务设置 90 分钟；分片不保证运行时间均分。本地 `make e2e-test` 仍运行完整的并行及串行测试集。

安装角色验证在 `isolated_installations` 范围选中时（包括所有 `src/**`、依赖和发布/打包变更）运行两个 Linux 任务，分别使用 Python 3.11 和 3.14。每个任务只构建一次 wheel，依次验证不带 extras 的 `core`，以及 `builtin`、`cli`、`builtin,cli`、`server,cli`，共五种角色。每个角色使用独立的虚拟环境、应用状态和临时目录，针对已安装 wheel 验证，排除 checkout 源码导入。core 角色检查未安装可选依赖时的公共导入。CLI 角色还检查安装无关的 SQLAlchemy、FastAPI 包后不会启用可选角色。各角色分别产生结果，任何角色失败都会使所属任务失败。全部十个 Python/角色组合仍受验证，同时减少八次 runner 分配和八次重复 wheel 构建。跨平台 `script_installation` 套件（`ubuntu-latest`、`macos-latest`、`windows-latest`）已从 `isolated_installations` 中拆分出来，仅在安装脚本、Ops/service/CLI 安装、Docker/发布、依赖、`ci:full` 和夜间运行时执行，其中 `installation-macos` 在 PR 和 push 中受 `[macos].script_installation` 控制。同样，`windows_portability`（`windows-unit-portability`）已从 `tests` 中拆出，仅在运行时/worker、Python 生命周期辅助、Ops/service/CLI 安装、Windows 便携性测试、依赖、`ci:full` 和夜间运行时执行。任务数量减少不代表已测得等待时间或吞吐量改善。

`ci:full` 在 PR 的 opened/synchronize/reopened/ready 事件中读取。给一个正在运行的 PR 添加标签不会再触发一套流水线；需要随后更新提交或重新打开 PR。手动 Main 使用 Actions 界面选择的仓库内 ref；fork PR 应在其来源仓库选择对应分支，不能把默认分支的通过结果当成 PR head 的通过结果。

## 数据库执行时间

普通 PR 和 `master` push 运行选中的 SQLite 检查。seekDB 和 OceanBase 回归任务通过 Main 的每日 UTC 18:00（北京时间次日 02:00）定时入口运行，也可以显式手动启动。定时任务验证默认分支，不能用夜间结果证明尚未合并的 PR head 已通过验收。工作流合入默认分支后，定时策略才会生效。

| 工作负载 | PR / `master` push | 夜间 Main | 手动 Main |
| --- | --- | --- | --- |
| Harness 回放 | 选中时运行 SQLite | SQLite 和 OceanBase | SQLite 和 OceanBase |
| 原生迁移、恢复、全文检索和验收 | 延后执行 | seekDB 和 OceanBase | seekDB 和 OceanBase |
| 已安装版本的升级验收 | 选中时运行全部 4 个 SQLite 配置 | 全部 12 个配置 | 默认全部 12 个；`seekdb-code` 仅供诊断 |
| Candidate schema 回放 | 选中时运行 SQLite | 全部 3 个后端 | 全部 3 个后端 |
| 历史 schema 采集 | 选中时运行 SQLite | 全部 3 个后端 | 全部 3 个后端 |
| 短锁探针 | 延后执行 | seekDB | 显式诊断 |

`ci:full`、共享输入、未知路径和缺失可信基线仍会扩大常规覆盖，但不会在 PR 或 push 中启用原生数据库任务。原生范围及其必需任务会一起从常规执行计划中移除。原生工作流的兜底条件和回放矩阵也遵守事件边界。

升级选择 `sqlite` 要求所有选中的用例通过，并记录延后运行的 seekDB/OceanBase 用例。该结果属于部分验收，不能生成发布产物或批准发布。夜间验收和正式发布继续要求完整矩阵，以及失败、清理和证据检查。需要合并前的原生数据库证据时，可以手动选择 PR 分支运行。

## 手动运行和每日报告

打开 **Actions → Main → Run workflow**，选择分支，将 `upgrade_selection` 保持为 `full`，即可执行包含 SQLite、seekDB 和 OceanBase 的完整验收。等价命令为：

```bash
gh workflow run master.yml --repo oceanbase/powercontext --ref master -f upgrade_selection=full
```

将 `master` 替换为仓库中的其他分支即可验证该分支。`automatic` 同样选择全部 12 个升级配置；`seekdb-code` 只选择诊断用升级子集，不能证明完整升级验收通过。该输入仅控制升级矩阵，不影响 Main 的其他测试范围。手动执行不会改变每日北京时间 02:00 的定时设置。

定时或手动触发的 **Main** 结束后，**Nightly CI report** 会生成报告，即使 Main 失败或被取消也会触发。查看入口是 **Actions → Nightly CI report**：打开对应运行，查看任务摘要，或下载 `nightly-ci-report-<run-id>-attempt-<attempt>-report-<report-attempt>`。产物包含 UTF-8 的 `report.md` 和机器可读的 `report.json`，保留 30 天。

报告记录源运行及执行次数、提交、分支、北京时间、Main 结论、各任务结果和执行耗时、异常步骤，以及日志和保留产物的链接。任务数量不是测试用例数量。跳过和取消会明确列出；API 数据获取不全时，报告会标为不完整，报告任务也会失败。报告任务成功只表示报告生成成功，不表示 Main 验收通过。重跑的任务结果限定在对应执行次数，产物清单则属于整个源运行，可能包含此前执行的产物。原始证据仍按各自产物的到期时间保留。

报告由独立的 `workflow_run: completed` 工作流生成，检出默认分支上的报告脚本，不执行或下载源运行中的代码。PR 和 push 结束时不会分配报告 runner。在发布任务摘要并上传报告产物之后，仅针对定时（`schedule`）触发的运行，工作流会额外使用 `issues: write` 权限维护带 `ci:nightly-failure` 标签、以 `<YYYY-MM-DD> Nightly CI Fail` 命名并区分失败与恢复隐藏去重标记的追踪 Issue：定时夜间运行失败、取消或报告数据不完整时，仅在其 `(run_id, attempt)` 高于最近已关闭追踪 Issue 的失败/恢复水位线且不早于最近一次成功的定时 `Main` 运行时才会新建追踪 Issue（或在存在未关闭追踪 Issue 时追加去重失败评论），避免重跑或延迟到达的已恢复/已关闭 attempt 报告误开重复 Issue；当定时夜间运行以 `success` 结束且报告数据完整、并且其 `(run_id, attempt)` 不早于该追踪 Issue 已记录的最新失败时，自动发表去重恢复评论并关闭该追踪 Issue（避免延迟到达的旧绿重跑误关新失败）。维护者也可将误报手动关闭，后续定时失败会按新日期另开追踪 Issue。手动 `workflow_dispatch` 运行只生成报告，不创建或修改 Issue。此监听工作流合入默认分支后生效，不发送邮件或聊天通知。

## 变更归属与基线

`.github/ci-paths.toml` 是归属表：`[suites]` 声明独立范围，`[shared.*]` 声明共同输入，`[macos]` 声明托管 macOS 触发输入，`[checks]` 声明该范围选中后必须成功的 Main 根任务。`nightly_suites` 标记原生专属范围，`[nightly_checks]` 将其前置任务加入定时或手动运行的门禁。新增范围必须同时声明终态任务。

- PR 使用 merge base 到完整 head 的三点差异，覆盖全部提交，不混入无关基线变更。
- 主干 push 比较同一 Main 工作流、同一分支上最近的成功祖先，最多检查 100 次成功 push。失败或取消的提交不会成为基线，其变更保留到后续比较。
- 无可信基线、API 不可用、历史缺失或 diff 失败时，选择当前事件允许的全部范围和完整 Python 矩阵。未知路径也保守回退，不能静默漏检。
- 通过 Git 读取完整差异，禁用重命名检测，同时考虑迁移前后的路径，不受原生 paths 文件数量截断影响。
- 根依赖（`pyproject.toml`、`uv.lock`）保守覆盖 Python 运行时消费者（不包含独立的 Rust `pc-mate` 工作区）。所有 `src/**` 变更都会保留完整的内部 Linux 覆盖，包括 `tests`、`isolated_installations`、`observability`、`evaluation` 以及全部纯 Linux 宿主/SDK 套件（普通 PR 不占 hosted macOS/Windows runner）；重型多 OS、hosted Windows 和升级套件则收拢到对应边界触发：`openapi/**`（文档、Desktop、skill 引导、harness 及全部宿主）、站点生成器扫描的 7 个公开 SDK 模块（`website`）、`server/**`、`client/**`、`http/**` 与 `transport.py`（SQLite `harness`）、`builtin/persistence/` 与 `server/database_*.py`（SQLite `upgrade`、`candidate_replay` 与 `harness`）、`builtin/runtime/` 与 `src/powercontext_integration_lifecycle/**`（`windows_portability`）、`cli/{zcode,pi,kimi_code}.py`（`zcode` / `kimi`），以及 `ops/`、`service/` 与核心 CLI 安装入口（`native`、`script_installation`、`managed_resources`、`upgrade`、`windows_portability` 与 `desktop`）。全量跨平台打包、Desktop 三端、hosted Windows 验收及原生数据库继续由对应目录变更、依赖变更、`ci:full` 和夜间运行覆盖。长时间锁观察是手动操作。历史 schema 捕获在自身输入变化时只运行 SQLite，夜间或手动运行时覆盖全部后端。短 seekDB 锁探针在夜间或手动运行，长时间锁观察仍保留手动入口。

例如：纯文档变更只选择网站和文档合约；Cindy 改动选择 Python 回归和 Cindy 包检查；持久化与迁移改动在 PR 中保留 SQLite 回归和升级验收，原生数据库验收在夜间或手动运行时使用真实引擎。

Helm chart 改动选择部署合约检查。托管资源生产器通过 Main 选择 Windows x86-64、macOS arm64 和 macOS x86-64 候选构建，在质量检查和被选中的 Python 测试通过后执行。Main 按相同的范围选择条件单独调用 Linux 目标；其结果不阻断 Main 的必需门禁，并非需要手动开启的目标。这些构建不再独立响应 PR。Ops、service 和依赖改动仍覆盖 Windows 与 Linux 候选构建，而托管 macOS 目标会延后，除非修改了 `[macos].managed_resources` 输入或出现未分类路径；无关的核心业务逻辑、网站或桌面 UI 改动不启动它们。候选产物仍需通过独立的资源资格验证流程才能用于交付。

共享辅助文件按实际消费者选择：干净迁移 runner 脚本同时选择升级验收，原生 managed-startup 在夜间或手动运行时成为必需任务；pnpm 缓存 action 同时覆盖 Python 测试环境及 Cindy 包。路径规则需要沿依赖关系判定，不能只看目录名称。

在 PR 和 `master` push 中，`[macos]` 控制 `desktop`、`managed_resources`、`native` 和 `script_installation` 范围内的托管 macOS 子任务（`desktop.yml` / `macos`、`managed-resource-candidates.yml` / `macos-arm64` 与 `macos-x86_64`、`native-service.yml` / `macos-launchagent`，以及 `installation.yml` / `installation-macos`）。API、根依赖、共享 CLI 交付以及非 macOS 的打包或 CI 策略改动仍会执行这些被选中工作流中的 Linux 和 Windows 检查，在保持 Main 必需根任务正常完成的同时不分配托管 macOS runner。直接涉及原生 macOS 的输入、未分类路径、缺失可信基线、`ci:full`、夜间定时运行和手动触发则会执行所有被选中的托管 macOS 任务。

## Harness 回放与 OceanBase 验收

可复用 E2E 工作流分别选择回放范围 `harness`，以及原生快照、HTTP、指标和归档回归范围 `oceanbase_acceptance`。

| 变更输入 | PR / push 回放任务 | 原生 OceanBase 验收 |
| --- | --- | --- |
| Bub 适配器或回放场景 | SQLite | 夜间或手动 |
| 原生 HTTP、指标或归档测试文件 | 无 | 夜间或手动 |
| 共用 Compose 定义或 harness 启动脚本 | SQLite | 夜间或手动 |
| 公共运行时、API 或根依赖 | SQLite | 夜间或手动，同时保留其他相关范围 |

夜间或手动运行中，两种范围同时选中时，OceanBase 部分共用一个任务和容器。任一种范围选中都会完成数据库启动与容量配置。仅选择原生验收时，不分配 SQLite 回放任务，也不安装 Bub 验证环境。选中的测试和证据必须成功，缺少报告或意外跳过都会使验收门禁失败。原生 JUnit 结果独立于回放产物保留。

OceanBase 验收任务的上限为 125 分钟：共享启动 15 分钟、原生回归 60 分钟、回放 40 分钟，另留 10 分钟用于诊断、证据和清理。回放包含镜像构建和独立的完整 Server schema 迁移。SQLite 回放保持 40 分钟的步骤上限，并另外预留 10 分钟用于启动、证据和清理。这些是上限，未选中的工作会跳过。原生进程的截止时间在自身步骤中开始计算，启动步骤显式传递容器 ID。原生报告校验和上传使用同一份 JUnit 文件。

Main 的 preflight 已检查全仓库的 lint 和格式；其 harness 验证运行 `make harness-test`，保留 harness 类型检查、场景测试、CLI 验证及 Compose 验证。独立运行仍通过 `make harness-lint` 检查格式；本地 `make harness-check` 同时执行两个目标。

`[exclusions].database` 中的精确测试路径使用 SQLite 或内存行为，仍由普通 Python 测试及其他匹配范围覆盖；`[exclusions].native` 同样排除匹配 `tests/test_service*.py` 但不涉及操作系统服务管理器的队列流可观测性测试。仅修改这些测试时，不启动被排除的原生服务或数据库验收。文件新增原生用例时，需要移除对应例外。例外不能抵消其他变更文件、共享夹具、公共运行时选择或全量兜底。升级验收被选中时，PR/push 运行全部 4 个 SQLite 配置，夜间运行全部 12 个配置。

这些规则减少局部改动带来的无关任务。公共运行时和 CI 策略改动仍保留广泛覆盖；runner 分钟和排队时间需要上线后实测。

## 依赖缓存存储

Harbor 任务容器有独立的文件系统；在 runner 中恢复依赖快照，不会填充内层的 apt、pip 或 uv 缓存。内部 runner 可通过 `PC_CI_PACKAGE_CACHE_ENDPOINT` 配置共享的[软件包下载服务](https://github.com/oceanbase/powercontext/blob/master/deploy/ci-package-cache/README.md)。Harness 将此地址经 Compose 传入，为 Debian 仓库和 Python 索引提供缓存。新容器仍从空的客户端缓存开始执行真实安装。服务将完整软件包持久保存，同一文件的并发未命中共用一次下载，并由服务负责镜像到官方源的回退。可变的软件包索引通过上游 ETag 或 Last-Modified 校验版本，未变化时复用本地内容，变化后重新获取，新增版本仍可发现；软件包哈希和 Debian 签名元数据保持不变。这些显式 helper 路径继续受支持，并与[自动下载覆盖范围](#automatic-download-coverage)中的透明路由共用对象存储。服务缓存受支持的下载，不缓存已安装环境或任意 URL。

自托管 Linux runner 提供 `PC_CI_CACHE_ENDPOINT` 时，共用缓存 action 会选择兼容 S3 的后端。以下配置由 runner Pod 提供，工作流文件不包含服务地址或凭据。

| 变量 | 含义 |
| --- | --- |
| `PC_CI_CACHE_ENDPOINT` | 内部兼容 S3 的服务地址 |
| `PC_CI_CACHE_BUCKET` | 已创建的缓存 bucket |
| `PC_CI_CACHE_ACCESS_KEY` | 由 runner 配置提供的访问密钥 ID |
| `PC_CI_CACHE_SECRET_KEY` | 由 runner 配置提供的访问密钥 |
| `PC_CI_CACHE_REGION` | 可选的签名区域，默认 `us-east-1` |

缓存步骤执行前，后端 helper 读取 Pod 继承的环境变量，通过 `backend` 输出 `s3` 或 `github`。配置了内部地址但缺少必填项时，配置校验会失败。未配置地址时，共用 action 继续使用 GitHub 缓存。Windows、macOS 和 GitHub 托管任务保持原缓存后端，包括托管任务的 Docker 构建缓存。Artifact 的上传和下载也仍使用 GitHub。

内部缓存通过 `runs-on/cache` 存储依赖与工具快照。已迁移任务中的 Python、pnpm、npm、pip、Cargo、Go、mise、OpenAPI generator 和 pre-commit 缓存使用共用 action。依赖安装和 pre-commit 环境准备完成后会在检查开始前保存快照；Rust 缓存也会在普通测试失败后保存。恢复 Rust 快照后会保留第三方依赖的编译结果，并重新构建工作区 crate，避免工作区之外的嵌入输入变化后仍使用旧二进制。恢复过程通过失效工作区编译指纹和构建脚本输出实现重建，不解析 registry 依赖，因此不完整的 registry 索引或稍后才配置的镜像不会阻断缓存恢复。取消任务或终止 runner 可能导致保存无法完成。GitHub 上已有的缓存对象不会自动复制；内部缓存和 runner 镜像都没有的软件包仍需从软件包源下载，命中缓存时则从内部服务传输内容。

npm helper 根据实际 Node/npm 版本及依赖文件或固定软件包版本生成内容下载缓存键，不恢复已安装的软件包。Bundle 构建根据 Python/pip 版本及导出的依赖清单缓存 pip HTTP 响应，本地构建的 wheel 不进入共享快照。Gateway TCK 任务还会缓存固定提交的上游源码。准备步骤在测试前填充这些缓存；原有的依赖安装、源码版本检查、构建和测试仍会执行。

Bundle 准备过程在隔离环境中安装固定版本的打包工具，并单独缓存其原始 wheel。依赖缓存使用原始依赖清单、工具版本清单及构建环境实际的 Python/pip 版本生成标识。优先使用兼容的锁定 wheel；没有兼容 wheel 时，先校验锁定源码归档，再使用这些工具离线构建。源码构建不限制包名或版本白名单，缺少后端时直接失败，不安装额外工具。每份 bundle 都保留原始依赖清单和源码到 wheel 的来源记录；生成产物的包身份与已校验输入一致后，安装清单才记录最终 wheel 的哈希。重新构建 wheel 不会改变下载缓存标识，也不会将该 wheel 发布到共享下载缓存。

Linux 托管资源候选构建分别缓存构建宿主的 Python 下载、按摘要寻址的原始输入文件，以及 Cargo 依赖和第三方编译结果。输入快照包含平台、目标、原始锁文件和解释器/构建工具版本清单，每份恢复的输入仍会重新校验哈希。软件包服务为固定解释器及 Python 文件、Ubuntu 仓库和 Rust 分发路径提供缓存，并保留镜像与官方源回退。版本匹配的预装 Rust 工具链会直接复用。恢复 Cargo 快照后，独立的锁定下载步骤使用 rsproxy sparse 索引，下载失败时回退原有 crates.io 配置；原生测试沿用选中的配置，不重试失败的测试。临时镜像配置位于 Cargo 缓存目录之外。准备阶段仍从当前 Git 源码和源码发行包进行构建，验收仍离线按哈希锁定安装两份全新候选、比较其字节并运行真实原生 Ops bundle。准备完成的输入、已安装环境和候选产物不进入共享缓存。候选产物与诊断继续保存在 GitHub，供贡献者查看。

Linux 候选验收需要真实的 systemd 用户管理器。`ci_native_user_manager.py` 通过 runner Pod 已有的 Docker daemon 启动管理器，使用 runner 环境变量 `PC_CI_NATIVE_MANAGER_IMAGE` 提供的固定摘要 runner 镜像。管理器使用独立的 PID、cgroup 命名空间，共享 Pod 网络和工作目录。其 `dbus-user-session` 安装使用现有 Ubuntu 缓存或镜像，并保留官方源回退。内层管理器和外层原生依赖安装均明确指定 APT 直连缓存或镜像主机，因为 Docker 自动注入的代理设置可能仅包含 APT 无法识别的 CIDR 绕过规则；其他仓库仍沿用原代理。外侧测试获得属于当前用户的真实私有 runtime 目录，其中仅暴露实际 session bus，不暴露跨命名空间的管理器私有 socket。原 Python 和 Rust 检查仍在 runner 中执行，原生支持断言保持不变。启动失败时 helper 清理自己的资源；诊断完成后，无论任务成功与否，清理步骤都会删除记录的容器及 runtime 目录。该环境不修改 worker 宿主服务，也不增加资源限制。

内部 Linux 镜像可以在 `/opt/powercontext-ci-tools` 下预装固定版本的 `license-eye` 可执行文件和 `skill-up`。工作流复用匹配的已安装工具，工具不存在时保留原有下载或构建路径。Helm 同样复用符合要求的已安装版本。

Docker 镜像缓存与依赖快照分开配置。Runner 可以通过 `PC_CI_OCEANBASE_435_IMAGE` 和 `PC_CI_OCEANBASE_442_IMAGE` 使用对应固定版本 OceanBase 镜像的内部副本，也可以通过 `PC_CI_DOCKER_REGISTRY_MIRROR` 为嵌套 E2E daemon 指定 Docker Hub 镜像缓存；runner 外层 daemon 需要单独配置镜像缓存。嵌套 harness 也可以直接接收 `POWERCONTEXT_E2E_DOCKER_REGISTRY_MIRROR`。未配置这些变量时，沿用原有公共镜像地址和 daemon 行为。配置显式存储的镜像副本时，应核对其平台摘要。普通受支持的公共 Docker Hub pull 会按需使用基础设施回源缓存，新 job 不需要镜像预热步骤。独立的内层 daemon 仍需单独配置并验证镜像路径。

内部 mise 缓存还会单独保存启动所需的二进制、版本记录和签名校验文件，并在已安装工具恢复后恢复该快照，避免旧工具快照覆盖这些文件。固定版本的上游 action 仍会在本地校验二进制、安装项目工具并导出环境。已安装工具精确命中时，仍可保存尚未命中的启动快照；显式指定 mise 版本时使用独立的启动缓存键。只发布文件齐全的启动快照；校验文件缺失时仅跳过缓存写入，不使已成功的工具安装失败。

普通 CI 使用源码 checkout 中的 `./.github/actions/` 本地 helper，嵌套 helper 也使用本地引用，因此解析它们不再下载第二份仓库归档。打包历史源码和准备 Gateway 发行工具时保留顶层 `$/` 引用：这些 helper 自包含，从自身 action 目录加载工具，同时根据指定 checkout 的源码生成指纹。这要求使用 GitHub.com 和 2.336.0 或更高版本的 runner，详见 GitHub 的[同仓库 action 引用发布说明](https://github.blog/changelog/2026-07-30-reference-same-repository-actions-with-self-repository-syntax/)。

内部 runner 不再在每个任务开始前预下载仓库归档。只有解析远程 action 引用时，runner 才会下载所需归档。包含嵌套 `$/` 引用的旧版工作流继续使用这一原生下载路径，其中的下载可以由 runner 基础设施的下载缓存提供，不代表每次都访问公网。历史源码打包仍使用工作流版本的工具。应核对基础设施实际支持的路径，不能默认任意 URL 都有缓存。

缓存服务的存储必须在 worker 回收后保留，且所有 runner Pod 都能访问该服务。helper 会让服务地址的主机绕过出口代理。服务部署、bucket 创建和持久存储由基础设施配置负责，仓库工作流不会创建这些资源。验收时应在不同 Pod 中分别保存和恢复缓存，验证 worker 移除后缓存仍可用，并比较真实 CI 的依赖安装耗时。仅通过 YAML 校验，不能证明后端可用或性能已经提升。

## 并发预算与取消

| 矩阵 | 每次运行的最大并发 | 失败策略 |
| --- | --- | --- |
| Python 测试 | 按可用 runner 调度 | 保留所有选中组合的结果 |
| 隔离安装，每个 Python 版本一个任务 | 按可用 runner 调度 | 单个任务尝试全部角色；任务失败后取消尚未结束的另一个 Python 任务 |
| 安装发布升级 | 按可用 runner 调度 | 保留全部用例与证据汇总 |
| OceanBase 干净迁移分片 | 按可用 runner 调度 | 保留全部分片与完整性检查 |
| Candidate replay | 按可用 runner 调度 | 保留所有后端结果 |
| 历史 schema 捕获 | 按可用 runner 调度 | 保留所有配置结果 |
| 托管资源候选构建 | Linux 按可用 runner 独立调度；独立的 Windows/macOS 矩阵最多 2 个 | 保留所有选中目标；独立 Linux 结果不阻断 Main 的必需门禁 |

内部 Linux 任务应使用可用 runner 资源，不随意增加 `max-parallel` 限制。上表记录当前工作流配置，托管候选构建的上限不约束独立的 Linux 任务。内部 runner 各自运行在独立 Pod 中，按完整的 Pod 资源声明调度，不超卖。Pending 需求驱动 worker 扩容，直至配置的资源池容量上限。使用 hosted runner 的例外任务和独立 fork 仓库的 hosted fallback，仍受 GitHub 托管额度约束。提高 `max-parallel` 不会增加任务或 worker 容量。

不要为了“保守”增加 `maxRunners`、写死测试 worker 数或预留固定容量，让可用资源闲置。任务确需限制时，应有正确性要求或实测资源约束作为依据。检查要覆盖工作流、runner 资源池配置和测试命令，按观测结果配置资源。正确性依赖、取消过时运行、明确采用的 fail-fast 有各自的用途，应保留，不能与随意限流混为一谈。

`max-parallel` 只限制一条矩阵运行，不限制整个仓库或组织。不能把多个 PR 放进一个普通 concurrency 组来模拟全局 semaphore：默认组只保留一个 pending 项，会替换其他 PR 的等待任务。正式发布也不能与普通 PR 共用取消组。

并发上限不会减少工作总量，还可能延长单个 PR 的完成时间。减少排队主要依靠跳过无关范围、消除重复入口、让短检查共用 runner、复用安装构建、缩小普通 PR 的兼容矩阵，以及取消被新提交替代的运行。运行时和 CI 策略改动仍需广泛验收，完成时间依然受组织可用容量影响。

按实测需求使用已有资源池，并计入共享容量的其他仓库。原生 Windows/macOS 容量仍单独管理。新标签或资源池必须先创建并验证，再修改 `runs-on`；不存在的标签只会一直排队。资源池隔离应解决已观察到的调度或能力问题，不预留缺乏依据的固定比例。

以下配置需要组织管理员在上线时操作，代码不会修改付费计划、预算、runner group 或组织并发额度：

1. 在组织 Settings → Actions → Runners 检查实际活跃任务、并发上限、OS 上限及其他仓库占用；同时核查预算、账单和服务状态。
2. 内部 Linux 任务应检查节点可分配资源、完整 Pod 声明、Pending 原因和扩容状态。调整前对照每个 job 在运行周期内的实际 CPU、内存峰值；CPU 声明占满不等于实际 CPU 占满。
3. 工作流合并并验证后，将稳定的 `CI result` 配置为合并必需检查，同时保留现有审批要求。quality 任务显示的检查名称为 `CI preflight`，许可证和范围检测是其内部步骤，不再提供独立状态检查；仍要求旧 quality、许可证或范围检查名称的规则需要替换。工作流改为可复用后，部分检查名称会带 Main 调用任务前缀，外部规则必须同步核对。

GitHub 语义参见 [concurrency](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency) 和 [当前任务与组织容量](https://docs.github.com/en/actions/how-tos/manage-runners/github-hosted-runners/view-current-jobs)。

## 汇总门禁

`CI result` 依赖 Main 的全部根任务：任何失败或取消都会阻断；被选中范围对应的根任务必须成功，意外 skipped 或缺失同样阻断。仅由范围选择或数据库执行时间策略明确排除的任务允许跳过。夜间运行意外跳过原生前置任务仍会阻断门禁。

`Upgrade release gate` 在前置检查成功后运行。只有在范围检测明确未选择升级时，它才接受验收任务跳过。选中的升级必须成功：PR/push 要求 SQLite，夜间要求完整矩阵。旧运行被取消后，汇总门禁不会再分配 runner；任务内部的必要清理和诊断仍保留 `always()`。升级发布继续检查全矩阵和证据文件，不能用 CI 路径判定替代发布验收。

升级证据收集在普通 case 失败后仍执行，缺失或失败的证据无法通过；整个运行被取消后停止。Harness Acceptance 显式检查 validate 成功及取消状态，跳过重复的子流程范围检测不会连带跳过 SQLite/OceanBase 验收矩阵。

## 处理当前积压

先按 job 检查，不把一个等待汇总的 workflow 算成整套矩阵尚未运行：

```sh
python3 scripts/ci_queue_report.py --repo oceanbase/powercontext \
  --max-runs 40 --output ./ci-queue.json
```

该命令只读，限制查询数量，输出采样覆盖范围和每条运行的真实 job 状态；不会取消、重试或修改任何任务。`workflow_age_minutes` 是整条运行的年龄，不能当成具体 job 的等待时间。查询不完整或出错不能解释成零积压。

处理顺序：

1. 按 PR 当前 head 和状态核对积压；仅清理已关闭或已被新 head 替代的旧运行。保留当前 head、主干最新验证、每日完整验证和发布任务。并发策略更新不应被当成已清理所有历史运行。
2. 如只剩被取消运行的汇总任务，核对父运行和 PR head 后清理旧运行；新工作流的取消条件用于防止重现。
3. 区分排队和正在运行的 job，也区分资源声明与实际占用。内部任务检查 Pod Pending 原因、节点容量和扩容失败；hosted 任务检查组织容量和预算。缩小矩阵不能替代容量排障。
4. 确定耗时发生在依赖下载、进程或服务启动，还是测试执行阶段。保留日志、浏览器 trace 和截图，Linux 失败优先在版本和运行配置对齐的内部 Pod 或 VM 复现，不靠反复外部重跑碰运气等绿。只有实测行为支持新的时间预算时才调整超时；保留行为断言，确定性缺陷先修复再重跑。

启用 `pytest_ci_diagnostics` 时，失败的 setup、call 和 teardown 报告包含阶段墙钟耗时、进程 CPU 时间，以及第二代 GC 的起止时间、线程 CPU 时间和回收数量。这些标量记录保存在 `failures.jsonl` 中；通过的阶段不额外输出事件。观察器不改变 GC 阈值、调度或截止时间。长暂停需要与失败操作的时间线对应，不能单凭它认定 GC 是原因。Dashboard 处理状态片段的警告另外区分读取期限到期、API 读取错误和其他 `TimeoutError`。

部署后连续观察至少一个完整工作日及一次每日完整验证：记录 ready PR 到基础检查完成、选中任务 job 级排队 p50/p95、实际 runner 分钟、取消但已消耗的分钟、每个 OS 的占用与失败重跑率。建议目标是基础检查 p95 小于 5 分钟、常规 PR 开始测试的等待 p95 小于 10 分钟；目标需要容量与运行数据验证，不是代码修改后的保证。

回滚时可将 PR profile 恢复为完整矩阵，同时保留统一入口、范围选择和取消修复。不要同时启用子工作流的自动触发和 Main 调用，否则会重新产生重复执行。

## 维护者合并前验证

1. 核对 PR 当前 head、base、run attempt 和实际 checkout SHA，区分分支 head、GitHub 生成的 synthetic merge 和最终合并提交。旧版全绿或其他分支的运行，不能证明新加入的代码、测试已经验证。
2. 逐个检查选中的 job。任务因 preflight 或其他前置失败而 skipped，不表示测试通过。保留有效依赖顺序并修复阻塞，不能通过删除依赖掩盖结果缺失。
3. 改动 runner 或下载路径时，验证新 runner 和尚未缓存的版本或提交，再验证另一个 runner 能复用缓存。使用共用配置，保留冷安装语义，并确认原生 macOS/Windows 检查仍在对应平台执行。
4. 修复后，在对齐环境中重复运行原始场景，评估已观察到的偶发性，再运行受影响套件。保留失败日志和产物。本地 fixture 或单次全绿不能代替受支持宿主、服务的验收。
5. 合并前重新确认 head 和结果。源码、测试、共用 setup 或 runner 配置变更可能使旧证据失效；应验证更新后的合并结果并记录剩余缺口。旧版全绿或选中任务 skipped 不能证明验收通过。

## 验证

```sh
uv run pytest -q tests/test_ci_changes.py tests/test_ci_pipeline.py \
  tests/test_upgrade_release_gate.py tests/test_workflow_actions.py tests/test_e2e_workflow_contract.py
uv run python scripts/check_workflow_actions.py .github/workflows .github/actions
actionlint -shellcheck= -pyflakes=
```

本地测试使用真实 Git 历史、模拟 Actions 元数据和实际执行的门禁脚本；它们验证选择、预算与终态合约，不能代替 GitHub 调度器、各原生 OS 和真实数据库验收。吞吐量改善应在上线后测量。
