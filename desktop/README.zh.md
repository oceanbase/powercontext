# PowerContext Desktop 预览版

这是 #1654 的 Windows、macOS 和可选 Ubuntu 24.04 Linux 内部工程预览。已建立 Tauri 2、React、TypeScript 和 Vite 独立工程，提供首页、连接、我的记忆、双语设置及浅色／深色／系统主题。无连接时保存和搜索不可用，不展示示例业务数据。

已实现连接配置、显式激活、身份与就绪检查和精确范围选择。已实现共享笔记表单、FTS 搜索和精确版本阅读；原生交互闭环仍待完整验收。当前不是已签名的正式发行版。

丢弃草稿、移除连接配置和未知写入再次提交均使用应用内双语确认框。初始焦点位于“取消”；Escape 或点击遮罩会取消操作，Tab 保持在对话框内，确认后仅执行所请求的操作。Scope 选择使用相同的模态交互；关闭后焦点返回实际触发按钮，按钮不可用时返回页面标题。

## Local Server 准备说明

默认启动页为总览。顶部“开始使用 PowerContext”引导提供“查看本机设置”和“添加连接”。前者打开并聚焦同一个“设置与诊断 → Local Server”准备说明页；当前预览尚未接入安装和恢复，相关集成仍由 [#2306](https://github.com/oceanbase/powercontext/pull/2306) 推进。后者进入现有连接编辑器。已保存配置可通过选择器精确打开，核对、检查后再明确启用。

连接激活后，引导打开共享的精确 Scope 选择器，只有明确选择成功才进入记忆页。已有 Scope 时，显示实际连接和完整 `scope_id`，提供现有保存、搜索、精确读取和复制流程的入口，并说明不可用操作。“连接之后”三步卡描述操作路径，不追踪首次记忆完成情况、使用次数或完整库存。“收起引导”会收起教程并保留下一步操作和恢复入口，“重新查看引导”可展开；该偏好仅保留到 Desktop 关闭。入口沿用键盘焦点、草稿丢弃确认、中英文和主题设置。

记忆页未连接时，“本地设置”进入并聚焦“设置与诊断 → Local Server”；“连接已有 Server”进入现有连接编辑器。选择任一路径都不会安装软件、激活连接、执行诊断或探测就绪状态。

也可直接进入设置查看 Local Server 说明；即使原生状态正在加载或不可用，说明仍可访问。区域明确标注 Desktop 安装、恢复及服务管理尚未接入，不据此判断本机是否已安装 Server 或服务是否运行。侧栏设置入口保持在底部。

请按[安装与运行](../docs/zh/docs/get-started/install-and-run.md)及[部署 Server](../docs/zh/docs/operate/deploy-server.md)独立准备 Server，并遵守文档中的平台适用范围。确认实际地址和认证方式，再保存、显式检查并激活连接，然后选择精确 Scope。Server 已运行不代表 Desktop 兼容性已验证；Desktop 会通过 Server 的协议发现、能力宣告和连接身份核验后再启用操作。已有独立运行的 Server 无需重复安装。应用内“使用帮助”可复制本说明的文档地址。

## 直接运行安装版

在本分支的 GitHub Actions「Desktop validation」成功运行中，下载并解压 `desktop-windows-internal-unsigned` 产物。当前产物未签名，供内部验证。

运行安装程序后，从开始菜单打开「PowerContext Desktop」。不需要先启动 Vite、Python 或本地 Server。没有可用 Server 时仍可查看界面与设置。开发模式请使用下方命令。

在 Windows「已安装的应用」中卸载 Desktop。卸载不负责删除 Server、业务数据库或 Agent 配置；不要把清理 Server 数据作为卸载桌面的步骤。

同一通道重复启动会唤醒已有窗口。应用运行期间独占连接配置存储，防止多个实例互相覆盖已保存的连接。旧保存任务完成后，不会清除新页面或新 Scope 中草稿的未保存提醒。

## 运行已安装的 Linux 预览版

Linux 包是可选的 Ubuntu 24.04 验收目标，需要在真实 GNOME Wayland 或 X11 登录会话中运行，不能用 Xvfb 或只测试浏览器页面代替。安装包使用当前用户的桌面会话，不安装系统级 systemd 单元。验收脚本只通过 `sudo -n` 临时安装和移除 Debian 包，不应替换已有的 Desktop 安装。

在仓库根目录准备好 Debian 包后，运行已安装 UI 的部分验收：

```sh
uv run --locked python desktop/tests/installed_linux_ui.py \
  --package "desktop/src-tauri/target/release/bundle/deb/PowerContext Desktop_0.1.0_amd64.deb" \
  --session-type wayland \
  --version 0.1.0 \
  --output build/linux-installed-ui-wayland.json
```

在 X11 GNOME 会话中把 `--session-type` 改为 `x11`。要验证升级，请通过 `--previous-package` 传入较早构建的 Beta 包；没有提供旧包时，报告会明确记录升级未测试。脚本会写入真实的保存连接配置和独立 SQLite Server 记录，在升级前后检查它们的可读性，通过 `tauri-driver` 和选定的 `WebKitWebDriver` 启动已安装的 Tauri 应用；日志和截图保存到临时目录之外，最后移除安装包并再次检查数据是否保留。要在普通正式安装包中测试连接、精确 Scope 选择、记忆保存/搜索/精确读取，需通过 `--product-server-wheel` 提供对应当前 Desktop API 契约的 Server wheel；脚本会在安装前核验 wheel 和契约清单。脚本运行期间不要手动点击窗口。这不是 #2111 的完整验收：安装包里的剪贴板粘贴回读、观察视图、个人服务设置、无障碍与布局检查仍未覆盖。部分验收报告不能用于关闭 #2111。

## 开发与构建

Windows 11 x64 上需要 Node 24.14.1、pnpm 11.13.1、Rust 1.95.0 MSVC、JDK 11 或更高版本（确保 `java` 位于 `PATH` 中）、Visual Studio C++ Build Tools、Windows SDK 和 Evergreen WebView2。前端在 Windows 上的构建目标是 Edge 111，对应 Tailwind CSS v4 的 Chromium 111 基线。安装后的用户程序不依赖 Node、Rust、Python 或本地 Server。

`generate` 和 `generate:check` 会启动基于 Java 的 OpenAPI Generator。首次运行时，`openapi-generator-cli` 可能从 Maven Central 下载固定版本的 Generator JAR，因此首次生成或漂移检查需要网络访问；后续运行可以复用已下载的 JAR。

从仓库根目录执行：

```powershell
rustup toolchain install 1.95.0-x86_64-pc-windows-msvc --profile minimal --component clippy --component rustfmt
$env:RUSTUP_TOOLCHAIN = '1.95.0-x86_64-pc-windows-msvc'
pnpm --dir desktop install --frozen-lockfile
pnpm --dir desktop desktop:dev
```

`pnpm --dir desktop build` 只构建前端。`pnpm --dir desktop desktop:build` 构建原生 release 程序和当前用户 NSIS 安装包，输出到 `desktop/src-tauri/target/release/bundle/nsis/`。完整检查入口见 [英文 README](README.md)。

缺少 WebView2 时，安装器配置为下载 Microsoft bootstrapper，需要网络。标准用户、无 WebView2、无 Python 的干净机器场景必须在隔离环境验证，不能通过卸载开发机依赖来模拟。

## 连接已有 Server

从首页选择「已有服务」，或在「服务与 Agent」打开连接对话框。填写服务地址并选择认证方式。远程服务使用 HTTPS，本机 HTTP 使用字面回环地址。Desktop 在检查连接时会自动发现 Server 协议、能力与连接身份。Bearer 凭据可保存在系统凭据库，也可仅用于本次会话。

如果要新建 HTTPS 连接，且服务使用私有 CA，请打开「高级设置」并粘贴管理员提供的 PEM 格式 CA 证书。Desktop 仅在此连接中额外信任该证书，并继续校验主机名。留空时仅使用系统信任库。

快速连接会打开可用的默认空间。如果服务允许按 ID 查询空间，但没有提供可访问的默认空间，请从顶部栏选择有权访问的空间。桌面端核对 Server 协议、能力、目标身份和凭据，验证通过的操作才可使用。

已保存的连接在退出 Desktop 后仍然可用。重新打开 Desktop 时，如果已保存的地址、Server 部署（`server_id`）、登录身份与空间访问权限均未变化，Desktop 会自动恢复上次打开的记忆空间。如果服务暂时无法连接，首页会提供「重试」。如果只有空间访问权限发生变化，Desktop 会保留已验证的服务，提示你从顶部栏选择其他空间。如果服务身份发生变化或无法验证（包括仅本次会话凭据失效或配置已修改），首页会说明需要确认的原因，允许你通过「使用此服务」确认已保存服务或打开「管理服务」，验证后再选择空间。

要更改已保存的远程地址，请从同一菜单选择「编辑连接」。如果连接使用 Bearer 认证，请输入新地址的凭据。保存编辑会结束该连接的当前上下文。请使用编辑后的连接并选择记忆空间，再继续写入。

## 显式就绪探测与连接身份

保存、检查、激活、刷新及普通 Scope／Memory 操作均不探测模型或依赖的就绪状态。
检查已保存配置后，可点击带有说明的“探测就绪状态”执行可选诊断；探测时间与连接检查时间分别记录。
探测失败不会授予或撤销业务权限、激活连接、切换 Scope 或丢弃输入。打开页面和重开 Desktop 均不会执行此操作。
探测等待期间，包括离开连接页后，独立获准的 Scope 和 Memory 操作仍可使用；诊断错误仅关联被探测的连接配置版本。

公开操作 `get_connection_identity` 在不探测 readiness、不要求 `server.observe` 的情况下返回实际部署、请求 Principal、
认证状态和 Access 模式。匿名 loopback 配置要求已验证的 `get_connection_identity` 证据，明确返回认证／Access 已禁用且 Principal 为空。
通用 503、选择“无 token”或先前的 readiness 结果均不能确立匿名身份。缺少 `get_connection_identity` 的旧 Server 需要升级。
身份／认证失败不会触发降级。部署、Principal、认证或 Access 模式变化会使活动上下文失效。能力观察被拒绝与逐项获得授权的 Memory 操作分别处理。

## 原生发现结果

连接检查通过现有原生传输调用公开的 `get_server_info` 和 `get_capabilities`。`CheckReport.discovery` 返回 `supported`、`missing`、`denied`、`unavailable`、`invalid` 或 `incompatible`，并包含观察到的 Server 元数据、安全错误，以及逐项操作的 `supported`／`attemptable`／`unsupported`／`unverified` 状态和原因。兼容的发现协议 minor 版本可增加响应及其嵌套版本、功能对象的可选字段。

兼容性直接根据 Server 宣告的协议元数据、功能契约、能力及 `get_connection_identity` 验证结果判定，不再使用静态兼容表。发现接口返回 404、401、503、无效响应、不兼容产品或必要 major 版本时默认关闭，不启用业务操作。缺失功能组、不支持的功能版本、缺失能力或缺失 operation ID 分别限制受影响的操作。发现元数据不授予权限，也不证明远端二进制身份。

已验证连接必须使用 `get_connection_identity`；未声明身份操作时，不能降级为仅检查 Principal。当已认证用户缺少 `server.observe` 导致 `get_server_info` 返回 403 时，成功的 `get_connection_identity` 检查将独立授权的操作标记为 `attemptable`。此时仅已验证的身份操作进入 `supportedOperations`。能力观察返回 403 时可独立尝试操作；其他能力查询失败会使全文搜索、原子记忆列表、精确修订读取、状态读取、编辑和遗忘保持不可用，直至重新检查成功。Scope 列举、默认范围查找、范围选择、Memory 和统计均通过 `get_connection_identity`，在发送请求前和返回私有结果前复核部署、Principal、认证和 Access 模式。身份变化或复核失败会清除活动上下文，使 Scope 选择、游标和进行中的读取失效。须明确重新连接以建立新上下文。仅软件包版本变化不视为部署变化。

已提交写入保留原始端点、`serverId`、Principal、Scope 和代次。写入后的身份复核失败时，即使 HTTP 返回成功也按结果未知处理：不返回私有正文或引用，不自动重放。写入恢复反馈显示原部署；断连后原始输入在当前窗口内作为只读恢复草稿保留，可明确复制或丢弃，不会填入新目标的表单，也不持久化；关闭窗口会丢失草稿。确认离开页面会丢弃草稿，晚到响应不能恢复已明确丢弃的输入。旧写入晚到不会使新激活的上下文失效。连接复查失败会移除旧缓存报告，避免继续显示过期的验证结果。

应用从调用原生提交开始，在内存中独立保留每次输入，不依赖表单是否仍存在。因此，并发读取触发自动断连时，即使写入还在等待回执，仍有只读副本可恢复。恢复界面区分进行中、结果未知、保存被拒绝和未取得回执的尝试。重试不会丢弃先前的未知输入，包括重试的写请求尚未发出就失败的情况。每次尝试有独立的本地标识：成功回执只清理该次输入，保存被拒绝时仍保留正文供明确恢复，明确丢弃只移除所选副本，确认离开页面则丢弃所有副本；晚到回执不能恢复已丢弃输入或清除另一尝试。每次输入最多 8192 UTF-8 字节；尚未成功保存的尝试会保留副本，直到成功、明确丢弃或关闭窗口。副本仅含用户输入及观察到的原目标元数据，不含 Server 返回的私有正文，不重放，也不持久化。

这些检查观察请求前后的身份；公开写入契约没有以 Server 身份为条件的前置约束，因此不能原子性阻止验证与发送之间的端点替换，也不能发现两次观察之间发生后又恢复的替换。发现信息不证明二进制身份。连接检查和普通身份复核不调用 readiness；就绪探测由独立诊断动作显式触发。

连接页分别展示发现状态和兼容性结论，说明观测接口 403 权限拒绝以及产品或 major 版本不兼容的原因。其他发现失败时业务操作保持不可用，修正连接或服务后须明确重新检查连接。就绪探测等待期间仍可检查或启用其他连接；切换上下文会使旧诊断结果失效，但不保证停止 Server 已在执行的工作。

Desktop 逐项检查操作。编辑要求 `replace_artifact`，遗忘同时要求 `get_atomic_memory_state` 和 `change_atomic_memory_lifecycle`。已验证的连接可以尝试 `supportedOperations` 中列出的操作或发现结果标记为 `attemptable` 的操作。不可用的操作会说明功能缺失、功能版本不兼容或未声明操作支持的原因。其他独立支持的操作仍可使用，总览也逐项展示记忆功能的可用性。原生层在请求时执行的授权和兼容性检查仍是最终依据。

工程边界：

- OpenAPI 自动派生的 TypeScript schema 和十七项 operation 映射，包含契约摘要及漂移检查。
- `desktop/openapitools.json` 固定 OpenAPI Generator CLI 版本，Rust 模板位于 `desktop/scripts/openapi-generator/rust/`。修改 OpenAPI 合同或模板后，在仓库根目录执行 `pnpm --dir desktop generate`，不要手动编辑生成的 `src-tauri/src/transport/wire.rs`；CI 通过 `pnpm --dir desktop generate:check` 检查生成结果是否漂移。
- Rust 自动派生的 IPC 类型与安全错误；凭据只写请求必须显式选择持久化或仅会话，成功回执只含存储模式，不含秘密或凭据标识。
- Windows Credential Manager、macOS Keychain 和 Linux Secret Service 原生适配器；保存失败直接报错，只有显式选择才采用仅会话内存，绝不把秘密降级写入连接配置。秘密类型不支持序列化，不实现 Debug。
- 使用系统证书信任的原生 HTTPS；可为单个客户端添加显式 CA，继续校验主机名。
- HTTP 仅允许 loopback，拒绝地址中的用户信息、查询、片段、反斜杠及路径逃逸；不继承代理、不跟随重定向。
- 连接超时 5 秒、完整请求超时 15 秒、响应上限 1 MiB、每个客户端最多 4 个并发读取；超限明确失败。
- 主窗口可调用明确列出的连接、Scope、记忆和诊断命令；没有通用 fetch、shell、文件、数据库或读取秘密的 IPC。

应用不启动 Server、不管理服务、不持久化正文或查询；关闭窗口即退出。当前语言和主题也仅保留于会话内。

[安全边界](SECURITY.md)记录具体约束。构建成功、Mock 测试和当前用户机器上的运行都不能代替标准用户、签名、通知冷启动激活、独立服务和 Agent 宿主验收。

## 服务与 Agent 检查

在「服务与 Agent」中，对已保存的服务选择「检查连接状态」。Desktop 通过 HTTP 查询 Server 的发现信息、存活状态、访问身份和能力。Agent 连接验证目前显示预览用的模拟结果。

## 按名称查找记忆空间

在「首页」或「记忆」中，打开顶部栏服务名称旁的空间选择器。在「按空间名称查找」中输入名称里连续的几个字符。例如，输入 `ase Ass` 就能找到 `Release Assistant`，即使该空间排在前 50 项之后。服务会跨页搜索空间名称。「加载更多空间」会继续当前搜索。清空输入框可返回未筛选列表的第一页。

遇到同名空间时，请核对名称下方的 ID。用 `↑` 和 `↓` 高亮目标空间，按 `Enter` 打开。「加载更多空间」会高亮新增结果中的第一项。如果在加载期间用方向键移动高亮，结果返回后仍会高亮你选定的 ID。勾号标明当前空间。按 `Esc` 可关闭选择器并保留当前空间。

首次搜索失败时，可用 `Tab` 移到「重试」。如果关闭选择器后 Desktop 提示连接中断，选择「重试读取」即可返回原空间。如果无法列出空间，但服务允许按精确 ID 查找，仍可选择「按 ID 选择空间」，输入有权访问的空间的完整 ID。

## 保存、搜索、编辑、遗忘和阅读记忆

打开「记忆」即可浏览当前空间。使用「状态」筛选，并通过「加载更多记忆」继续查看。关键词搜索最多返回十条使用中的记忆。打开任一列表项可读取精确版本，点击「复制内容」可复制原文，展开「版本详情」可复制引用。「记忆来源」会列出关联的来源。要保存一条记忆，点击「录入记忆」并确认服务和空间。当连接支持相应能力时，可通过「编辑」携带 `If-Match` 前置条件保存新版本，或通过「遗忘」将该记忆移出主动召回并保留历史版本。编辑时勾选「保留现有摘要」可沿用当前摘要。摘要与原正文的默认前缀一致时，该选项默认不勾选。若自定义摘要恰好与前缀相同，可手动勾选以保留。取消勾选会根据新正文重新生成摘要。如果写入结果未知，先在原空间搜索确认状态，再决定是否重试。

## 当前范围的存量与用量

连接支持空间统计时，首页展示当前空间的存量快照、已记录
的 UTC 模型用量和召回 token 估算。缺失 token 数保持“未知”；估算不代表账单
节省或质量提升。每个图表均有等价表格，滚动区域可通过键盘聚焦。统计错误不禁用
独立的 Memory 操作。详见[开发契约](../docs/zh/development/desktop-statistics.md)。

## Windows 安装包冒烟验证

Windows GitHub Actions 构建未签名的 NSIS 安装包，并将其安装到含中文字符的临时路径。测试通过与 WebView2 版本匹配且带有 Microsoft 签名的 WebDriver，确认打包应用能渲染首次使用界面。随后卸载桌面端，核对安装目录外的文件完整性。

连接、记忆保存、搜索和精确读回由独立的[原生 SQLite Server 验证](tests/real_server.py)覆盖，使用实时协议发现与 `get_connection_identity` 验证真实 Server wheel。

## 在 macOS 上构建

Desktop 应用要求 macOS 15.0 或更高版本。前端以 macOS 15.0 自带的 [Safari 18 对应的 WebKit](https://webkit.org/blog/15865/webkit-features-in-safari-18-0/) 为构建目标，满足 [Tailwind CSS v4 的 Safari 16.4 基线](https://tailwindcss.com/docs/compatibility#browser-support)。

开发需要 macOS 15.0 或更高版本、Xcode 命令行工具（`xcode-select --install`）、Node **24.14.1**、pnpm **11.13.1**、Rust **1.95.0** 和 **JDK 11 或更高版本（确保 `java` 位于 `PATH` 中）**。请在目标架构（Apple Silicon 或 Intel）上构建。

`lint` 和 `build` 包含 `generate:check`，会启动 Java OpenAPI Generator。首次运行可能从 Maven Central 下载固定版本的 JAR，因此需要网络访问；后续运行可以复用已下载的 JAR。

```sh
cd desktop
pnpm install --frozen-lockfile
pnpm desktop:dev
# Or build the app bundle and disk image:
pnpm desktop:build
```

应用位于 `src-tauri/target/release/bundle/macos/`，安装镜像位于 `src-tauri/target/release/bundle/dmg/`。打开 DMG 并把应用拖入「应用程序」后启动 **PowerContext Desktop**。更新时先退出 Desktop，再用新版 DMG 替换「应用程序」里的应用。记忆操作需要已有独立 Server。Bearer 凭据可持久保存到 macOS 钥匙串，也可显式选择仅本次会话。移除应用不会删除 Server 数据或钥匙串凭据；如需一并删除凭据，请先在应用内移除已保存的连接配置。

构建产物是未签名的内部预览。Developer ID 签名、公证、干净机器上的 Gatekeeper、辅助功能权限、真实输入法输入以及安装版钥匙串弹窗仍需单独验收。macOS CI 任务会测试 Apple Silicon 和 Intel 构建，但任务本身的存在不代表运行已通过。
最低版本的安装验收步骤见 [macOS 验收流程](../docs/zh/development/desktop-delivery-plan.md#macos-内部预览)，由 [#2109](https://github.com/oceanbase/powercontext/issues/2109) 跟踪。
