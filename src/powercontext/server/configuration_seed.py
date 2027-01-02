# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""PowerContext 统一配置参数定义。

复用现有配置模型。导入本文件不会构造 ServerSettings、读取部署配置或连接数据库。

CONFIG_PARAMETERS 定义全部受管可写参数。首次初始化时按所属作用域一并接管。
global 由同一主库的所有 Server 共享, server 按 config_id 独立取值。两者互不继承。
READONLY_PARAMETERS 定义只读项。mirror 在 pc_config_parameters 中保存共享镜像。direct 从原入口直接读取。
只读项不接受配置修改或显式赋值。部署私有字段不自动注册。

dynamic 是目标能力。必须通过组件切换、在途任务保护和失败恢复验证后才能开放。
字段声明来自 Pydantic。组合约束仍须对合并后的完整配置使用原模型和业务校验。
启动入口负责识别显式赋值。显式 null 和显式设置的默认值都要保留。
结构化预算每项保存一个 JSON 值。保留显式提供的子字段, 省略未提供的键。
展开默认子字段会改变推理预算来源, 还可能改变已有 Dream 任务校验的模型配置标识。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal, get_args

from pydantic import BaseModel, TypeAdapter
from pydantic.fields import FieldInfo

from powercontext.builtin.runtime.config import InferenceConfig, RuntimeConfig
from powercontext.server.settings import HttpConfig, ServerLoggingConfig, ServerSettings

Section = Literal["server", "runtime", "inference"]
Level = Literal["global", "server"]
EditLevel = Literal["dynamic", "static"]

GLOBAL: Final = "global"
SERVER: Final = "server"
DYNAMIC: Final = "dynamic"
STATIC: Final = "static"

# 字段在 ServerSettings 下的路径仅用于定位原定义。对外始终使用扁平参数名。
_MODELS: dict[type[BaseModel], tuple[Section, str]] = {
    ServerSettings: ("server", ""),
    HttpConfig: ("server", "http."),
    ServerLoggingConfig: ("server", "logging."),
    RuntimeConfig: ("runtime", "runtime."),
    InferenceConfig: ("inference", "inference."),
}


@dataclass(frozen=True, slots=True)
class Parameter:
    """引用现有字段。通过 name 指定与原字段不同的公开名称。"""

    model: type[BaseModel]
    field: str
    level: Level
    edit_level: EditLevel
    description: str
    unit: str | None = None
    name: str = ""
    # Only future additions need a release boundary. Never reconstruct a missing old record.
    introduced_in: str | None = None

    def __post_init__(self) -> None:
        if self.model not in _MODELS or self.field not in self.model.model_fields:
            msg = f"Unknown configuration field: {self.model.__name__}.{self.field}"
            raise ValueError(msg)
        if not self.name:
            object.__setattr__(self, "name", self.field)

    @property
    def section(self) -> Section:
        return _MODELS[self.model][0]

    @property
    def source(self) -> str:
        return _MODELS[self.model][1] + self.field

    @property
    def field_info(self) -> FieldInfo:
        return self.model.model_fields[self.field]

    @property
    def data_type(self) -> object:
        """保留原始类型。支持枚举、Optional 和嵌套预算对象。"""
        return self.field_info.annotation

    @property
    def nullable(self) -> bool:
        return type(None) in get_args(self.data_type)

    @property
    def default_value(self) -> object:
        """返回模型声明的默认值。预算对象写入时须保留子字段的显式赋值信息。"""
        return self.field_info.get_default(call_default_factory=True)

    def field_schema(self) -> dict[str, object]:
        """字段级 JSON Schema。包含可表达的数值范围、枚举和可空性。"""
        return TypeAdapter(self.field_info.rebuild_annotation()).json_schema()


@dataclass(frozen=True, slots=True)
class ReadOnly:
    """source 指明镜像取值或直接读取的来源。只允许返回经筛选的字段。"""

    name: str
    section: Section
    source: str
    description: str
    read_mode: Literal["mirror", "direct"]
    edit_level: Literal["readonly"] = "readonly"

    @property
    def level(self) -> Literal["global"] | None:
        """只有共享镜像在配置参数表中占用记录。"""
        return "global" if self.read_mode == "mirror" else None


# 一、受管可写参数
CONFIG_PARAMETERS: tuple[Parameter, ...] = (
    # Server · 日志级别和请求并发按实例设置。普通 HTTP 请求体、插件 API 和 Source 内容的大小上限分别在部署内统一。
    Parameter(ServerLoggingConfig, "level", SERVER, STATIC, "Server 日志级别", name="logging_level"),
    Parameter(HttpConfig, "max_concurrent_requests", SERVER, DYNAMIC, "单进程 HTTP 并发请求上限"),
    Parameter(HttpConfig, "max_request_body_bytes", GLOBAL, DYNAMIC, "普通 HTTP 请求体上限", unit="B"),
    Parameter(ServerSettings, "source_content_max_chars", GLOBAL, STATIC, "单条 Source 内容字符上限", unit="字符"),
    # Server · 各 Server 进程独立重扫插件目录并管理宿主进程。插件目录由部署侧指定。
    Parameter(ServerSettings, "plugins_rescan_seconds", SERVER, STATIC, "插件目录重扫间隔。0 关闭周期重扫", unit="s"),
    Parameter(
        ServerSettings, "plugin_api_max_body_bytes", GLOBAL, DYNAMIC, "插件路由请求体和响应体的大小上限", unit="B"
    ),
    Parameter(
        ServerSettings, "plugin_host_processes", SERVER, DYNAMIC, "按插件名覆盖宿主进程上限。未指定的插件沿用自身声明"
    ),
    Parameter(
        ServerSettings,
        "plugin_total_host_processes",
        SERVER,
        DYNAMIC,
        "单个 Server 进程的插件宿主进程总上限。null 不限制总数。每个插件的首个常驻进程始终允许启动",
    ),
    # Runtime · 同一次检索使用同一套参数。请求显式指定 fusion 时优先使用请求值。
    # 两项权重不能同时为零。启用门控时追加轮次的相似度门槛必须符合原有顺序约束。
    Parameter(RuntimeConfig, "recall_fts_weight", GLOBAL, DYNAMIC, "混合检索的全文召回权重"),
    Parameter(RuntimeConfig, "recall_vector_weight", GLOBAL, DYNAMIC, "混合检索的向量召回权重"),
    Parameter(RuntimeConfig, "recall_gate_enabled", GLOBAL, DYNAMIC, "启用召回充分性判断"),
    Parameter(RuntimeConfig, "recall_gate_max_rounds", GLOBAL, DYNAMIC, "首轮后最多追加的检索轮数"),
    Parameter(RuntimeConfig, "recall_gate_min_candidates", GLOBAL, DYNAMIC, "判定召回充分所需的最少候选数"),
    Parameter(RuntimeConfig, "recall_gate_min_top_score", GLOBAL, DYNAMIC, "最优候选分数下限"),
    Parameter(RuntimeConfig, "recall_gate_min_top_gap", GLOBAL, DYNAMIC, "同一评分族内最高分与均值的最小差值"),
    Parameter(RuntimeConfig, "recall_gate_min_lexical_overlap", GLOBAL, DYNAMIC, "词法覆盖率下限"),
    Parameter(
        RuntimeConfig, "recall_gate_round1_min_semantic_similarity", GLOBAL, DYNAMIC, "第一轮追加检索的相似度下限"
    ),
    Parameter(
        RuntimeConfig, "recall_gate_round2_min_semantic_similarity", GLOBAL, DYNAMIC, "第二轮追加检索的相似度下限"
    ),
    Parameter(RuntimeConfig, "recall_gate_allow_with_rerank", GLOBAL, DYNAMIC, "启用重排时是否允许追加检索"),
    Parameter(RuntimeConfig, "context_assembly_max_entries", GLOBAL, DYNAMIC, "显式上下文组装中各分段条数之和的上限"),
    # 请求的总等待预算和每个模型调用的超时各自独立。请求开始后不得重新分配等待预算。
    Parameter(
        RuntimeConfig,
        "recall_embedding_timeout_seconds",
        GLOBAL,
        DYNAMIC,
        "一次上下文准备中各 Scope 和召回轮次共用的查询向量等待预算",
        unit="s",
    ),
    # Runtime · 自动准入由 Leader 执行。停用不撤回已接纳的任务。周期与配置刷新无关。
    # 正数间隔启用。null 关闭。Profile 使用独立开关及原有 Scope Policy。
    # 开启须检查已有处理能力和绑定。校验 Cron 和时区时沿用 RuntimeConfig 的规则。
    Parameter(RuntimeConfig, "memory_schedule_seconds", GLOBAL, DYNAMIC, "Memory 自动处理间隔", unit="s"),
    Parameter(RuntimeConfig, "topic_memory_schedule_seconds", GLOBAL, DYNAMIC, "Topic Memory 自动处理间隔", unit="s"),
    Parameter(RuntimeConfig, "experience_schedule_seconds", GLOBAL, DYNAMIC, "Experience 自动处理间隔", unit="s"),
    Parameter(RuntimeConfig, "profile_schedule_enabled", GLOBAL, STATIC, "启用 Profile 自动处理"),
    Parameter(RuntimeConfig, "profile_cron", GLOBAL, DYNAMIC, "Profile 自动处理的 Cron 表达式"),
    Parameter(RuntimeConfig, "profile_timezone", GLOBAL, DYNAMIC, "Profile 自动处理的时区"),
    # Runtime · 自动批准的 Scope 列表由主库共享。继续执行原有的授权检查。
    Parameter(RuntimeConfig, "experience_auto_approve_scopes", GLOBAL, STATIC, "允许自动批准 Experience 的 Scope 列表"),
    Parameter(RuntimeConfig, "skill_auto_approve_scopes", GLOBAL, STATIC, "允许自动批准 Skill 的 Scope 列表"),
    # Runtime · 每个派发进程独立计数。降低上限只限制后续派发。
    Parameter(RuntimeConfig, "memory_max_workers", SERVER, DYNAMIC, "Memory Worker 并发上限"),
    Parameter(RuntimeConfig, "topic_memory_max_workers", SERVER, DYNAMIC, "Topic Memory Worker 并发上限"),
    Parameter(RuntimeConfig, "experience_max_workers", SERVER, DYNAMIC, "Experience Worker 并发上限"),
    Parameter(RuntimeConfig, "skill_max_workers", SERVER, DYNAMIC, "Skill Worker 并发上限"),
    Parameter(RuntimeConfig, "handoff_max_workers", SERVER, DYNAMIC, "Handoff Worker 并发上限"),
    Parameter(RuntimeConfig, "prompt_max_workers", SERVER, DYNAMIC, "Prompt Worker 并发上限"),
    Parameter(RuntimeConfig, "profile_max_workers", SERVER, DYNAMIC, "Profile Worker 并发上限"),
    # 同一次派发固定使用同一超时值。认领期限另加原有宽限时间。仅后续派发使用新值。
    Parameter(RuntimeConfig, "memory_worker_timeout_seconds", SERVER, DYNAMIC, "Memory Worker 超时", unit="s"),
    Parameter(
        RuntimeConfig, "topic_memory_worker_timeout_seconds", SERVER, DYNAMIC, "Topic Memory Worker 超时", unit="s"
    ),
    Parameter(RuntimeConfig, "experience_worker_timeout_seconds", SERVER, DYNAMIC, "Experience Worker 超时", unit="s"),
    Parameter(RuntimeConfig, "skill_worker_timeout_seconds", SERVER, DYNAMIC, "Skill Worker 超时", unit="s"),
    Parameter(RuntimeConfig, "handoff_worker_timeout_seconds", SERVER, DYNAMIC, "Handoff Worker 超时", unit="s"),
    Parameter(RuntimeConfig, "prompt_worker_timeout_seconds", SERVER, DYNAMIC, "Prompt Worker 超时", unit="s"),
    Parameter(RuntimeConfig, "profile_worker_timeout_seconds", SERVER, DYNAMIC, "Profile Worker 超时", unit="s"),
    # Runtime · 进程内资源在启动时创建。
    Parameter(RuntimeConfig, "scope_cache_size", SERVER, DYNAMIC, "进程内 Scope 缓存容量"),
    Parameter(RuntimeConfig, "model_usage_queue_capacity", SERVER, STATIC, "模型用量统计队列容量"),
    Parameter(RuntimeConfig, "recall_token_queue_capacity", SERVER, STATIC, "召回 Token 统计队列容量"),
    Parameter(
        RuntimeConfig, "generation_concurrency", SERVER, STATIC, "生成任务和 Topic Memory 写入各自使用的进程内并发上限"
    ),
    # Leader 控制入队及扫描。每个消费进程单独控制出队节奏和进程复用。
    Parameter(RuntimeConfig, "artifact_processing_queue_limit", GLOBAL, DYNAMIC, "每个处理绑定的队列入队水位"),
    Parameter(
        RuntimeConfig,
        "artifact_processing_scan_interval_seconds",
        GLOBAL,
        DYNAMIC,
        "扫描待处理任务及重试释放任务认领的间隔",
        unit="s",
    ),
    Parameter(
        RuntimeConfig,
        "artifact_processing_pop_interval_seconds",
        SERVER,
        DYNAMIC,
        "有空闲 Worker 时的出队间隔",
        unit="s",
    ),
    Parameter(RuntimeConfig, "worker_reuse", SERVER, STATIC, "允许在 Linux 上复用满足条件的 Worker 进程"),
    # Runtime · 统计队列。关闭时沿用写入和刷出两部分等待预算。
    Parameter(
        RuntimeConfig, "model_usage_write_timeout_seconds", SERVER, STATIC, "模型用量和统计记录的写入超时", unit="s"
    ),
    Parameter(
        RuntimeConfig, "model_usage_flush_timeout_seconds", SERVER, STATIC, "等待模型用量队列刷出的时限", unit="s"
    ),
    Parameter(
        RuntimeConfig,
        "recall_token_write_timeout_seconds",
        SERVER,
        STATIC,
        "召回 Token 统计写入及估算所需的读取超时",
        unit="s",
    ),
    Parameter(
        RuntimeConfig,
        "recall_token_flush_timeout_seconds",
        SERVER,
        STATIC,
        "等待召回 Token 统计队列刷出的时限",
        unit="s",
    ),
    # Runtime · Memory 提取、重排和决策。组装写入门控时使用部署侧的隐私边界和脱敏设置。
    Parameter(RuntimeConfig, "memory_extraction_profile", GLOBAL, STATIC, "Memory 提取指令使用的场景"),
    Parameter(RuntimeConfig, "memory_rerank_enabled", GLOBAL, STATIC, "启用 Memory 重排。需可用的重排资源"),
    Parameter(
        RuntimeConfig,
        "memory_rerank_candidate_limit",
        GLOBAL,
        DYNAMIC,
        "启用重排时的候选池目标规模。检索上限取该值和请求 limit 中的较大值",
    ),
    Parameter(RuntimeConfig, "decision_assistance_enabled", GLOBAL, STATIC, "启用决策辅助"),
    Parameter(
        RuntimeConfig,
        "decision_observation_retention_days",
        GLOBAL,
        DYNAMIC,
        "决策观察记录保留天数。null 不按天数清理, 设置后追加记录时会清理过期数据",
        unit="d",
    ),
    Parameter(RuntimeConfig, "memory_write_gate_enabled", GLOBAL, STATIC, "启用 Memory 写入决策门控"),
    Parameter(RuntimeConfig, "memory_write_gate_mode", GLOBAL, STATIC, "Memory 写入决策门控模式"),
    Parameter(RuntimeConfig, "memory_write_gate_hold_on", GLOBAL, STATIC, "表示写入证据不足的判定结果"),
    Parameter(RuntimeConfig, "memory_write_gate_threshold", GLOBAL, STATIC, "写入决策置信度阈值。null 表示未设置阈值"),
    # Runtime · 标签限制、处理窗口和历史候选
    Parameter(RuntimeConfig, "tag_max_per_artifact", GLOBAL, STATIC, "每个制品的标签数量上限"),
    Parameter(RuntimeConfig, "tag_max_query_labels", GLOBAL, STATIC, "一次查询的标签数量上限"),
    Parameter(
        RuntimeConfig, "source_window_limit", GLOBAL, DYNAMIC, "Memory 和 Experience 等处理路径的默认 Source 窗口上限"
    ),
    Parameter(
        RuntimeConfig,
        "profile_max_sources_per_window",
        GLOBAL,
        DYNAMIC,
        "Profile 窗口的 Source 上限, 还受已有 Profile 和 Prompt 预留位置限制",
    ),
    Parameter(
        RuntimeConfig,
        "topic_memory_source_window_limit",
        GLOBAL,
        DYNAMIC,
        "Topic Memory 窗口的 Source 上限。实际取配置值和 100 中的较小值",
    ),
    Parameter(
        RuntimeConfig,
        "topic_memory_generation_concurrency",
        SERVER,
        DYNAMIC,
        "单个 Topic Memory Worker 内的生成并发上限。持有共享事务时按 1 执行",
    ),
    Parameter(RuntimeConfig, "topic_memory_history_max_candidates", GLOBAL, DYNAMIC, "历史 Topic 候选数上限"),
    Parameter(
        RuntimeConfig, "topic_memory_history_min_candidates", GLOBAL, DYNAMIC, "保底候选数。不得超过历史候选上限"
    ),
    Parameter(RuntimeConfig, "topic_memory_history_rrf_threshold", GLOBAL, DYNAMIC, "历史 Topic 归一化 RRF 分数门槛"),
    # Runtime · Atomic Memory 关联检索与处理
    Parameter(RuntimeConfig, "atomic_memory_related_mode", GLOBAL, STATIC, "Atomic Memory 关联检索模式"),
    Parameter(RuntimeConfig, "atomic_memory_related_max_distance", GLOBAL, DYNAMIC, "关联检索允许的最大向量距离"),
    Parameter(RuntimeConfig, "atomic_memory_related_page_size", GLOBAL, DYNAMIC, "关联检索分页大小"),
    Parameter(RuntimeConfig, "atomic_memory_related_fts_fallback", GLOBAL, STATIC, "关联检索允许回退到全文检索"),
    Parameter(RuntimeConfig, "atomic_memory_comparison_batch_size", GLOBAL, DYNAMIC, "Atomic Memory 每批比较数量"),
    Parameter(
        RuntimeConfig,
        "atomic_memory_input_tokens_limit",
        GLOBAL,
        STATIC,
        "Atomic Memory 输入 Token 上限, 同时用于 Core 能力声明",
        unit="token",
    ),
    Parameter(
        RuntimeConfig,
        "atomic_memory_restore_retry_budget",
        GLOBAL,
        DYNAMIC,
        "Atomic Memory 恢复冲突的重试次数。0 表示不重试",
    ),
    # 只接管密钥标识。签名密钥仍由部署侧提供。
    Parameter(
        RuntimeConfig,
        "atomic_memory_preview_signing_key_id",
        GLOBAL,
        STATIC,
        "Atomic Memory 预览令牌签名密钥标识。切换后旧标识签发的令牌无法通过验证",
    ),
    Parameter(
        RuntimeConfig,
        "atomic_memory_preview_ttl_seconds",
        GLOBAL,
        DYNAMIC,
        "新签发的 Atomic Memory 预览令牌有效期",
        unit="s",
    ),
    # Runtime · Dream。已创建的任务沿用各自持久化的预算。
    Parameter(RuntimeConfig, "dream_max_pending_per_scope", GLOBAL, DYNAMIC, "单个 Scope 的待处理 Dream 数量上限"),
    Parameter(RuntimeConfig, "dream_budget", GLOBAL, DYNAMIC, "新建 Dream 任务的证据、模型调用、输出及时间预算"),
    # Runtime · 历史向量回填
    # 以下五项的声明默认值均为 null, 表示沿用数据库后端的默认值。
    # 配置表保留 null, 沿用 resolve_vector_backfill_config 按实际后端解析默认值。
    Parameter(
        RuntimeConfig, "vector_backfill_batch_size", SERVER, DYNAMIC, "回填每页扫描条数。null 时所有后端均为 20 条"
    ),
    Parameter(
        RuntimeConfig, "vector_backfill_concurrency", SERVER, STATIC, "单个回填管理器的并发上限。null 时所有后端均为 1"
    ),
    Parameter(
        RuntimeConfig,
        "vector_backfill_requests_per_second",
        SERVER,
        DYNAMIC,
        "回填请求速率上限。null 时所有后端均为每秒 1 次",
        unit="请求/s",
    ),
    Parameter(
        RuntimeConfig,
        "vector_backfill_commit_max_vectors",
        SERVER,
        DYNAMIC,
        "回填单次提交的目标向量数。null 时 SQLite 为 5, SeekDB 和 OceanBase 为 20",
    ),
    Parameter(
        RuntimeConfig,
        "vector_backfill_write_pause_ms",
        SERVER,
        DYNAMIC,
        "回填写入间隔。null 时 SQLite 为 30 ms, SeekDB 和 OceanBase 为 10 ms。0 表示不等待",
        unit="ms",
    ),
    # Inference · 所有 config_id 共用模型标识。未指定的重排或决策模型保留 null。
    Parameter(InferenceConfig, "generation_model", GLOBAL, STATIC, "生成模型的完整标识"),
    Parameter(InferenceConfig, "rerank_model", GLOBAL, STATIC, "重排模型标识。未指定时复用生成模型"),
    Parameter(InferenceConfig, "decision_model", GLOBAL, STATIC, "决策模型标识。未指定时复用生成模型"),
    # 生成服务地址由整个部署共享, 重排和决策服务地址按 config_id 管理。地址不含认证信息。未指定时保留 null。
    # 写入前必须独立检查地址安全性。AnyHttpUrl 仅校验 URL 格式。不能代替凭据检查。
    # 清空重排或决策模型时, 检查各 config_id 是否仍有依赖该模型的独立地址。
    Parameter(InferenceConfig, "generation_base_url", GLOBAL, STATIC, "生成服务地址。需配置生成模型"),
    Parameter(InferenceConfig, "rerank_base_url", SERVER, STATIC, "重排服务地址。需独立配置重排模型"),
    Parameter(InferenceConfig, "decision_base_url", SERVER, STATIC, "决策服务地址。需独立配置决策模型"),
    # Inference · 流式传输设置按 config_id 管理, 可根据实际端点和代理链路调整。
    Parameter(
        InferenceConfig,
        "generation_streaming",
        SERVER,
        STATIC,
        "生成、重排和决策的流式传输模式。auto 仅对支持的 Provider 启用",
    ),
    Parameter(
        InferenceConfig,
        "generation_stream_idle_timeout_seconds",
        SERVER,
        STATIC,
        "生成、重排和决策的流式连接空闲时限",
        unit="s",
    ),
    # Inference · 按操作指定的编码优先。前缀提取服务地址和请求头仍由部署侧提供。
    Parameter(InferenceConfig, "atomic_memory_input_encoding", GLOBAL, STATIC, "Atomic Memory 的默认输入编码模式"),
    Parameter(
        InferenceConfig,
        "input_encoding",
        GLOBAL,
        STATIC,
        "按操作指定输入编码模式。未指定的 Atomic Memory 操作沿用其默认模式。其他操作缺省为 off",
    ),
    Parameter(
        InferenceConfig,
        "prefix_extraction_cached_input_ratio",
        SERVER,
        DYNAMIC,
        "前缀提取时缓存命中与未命中的输入 Token 单价之比",
    ),
    # Inference · 调用限制与预算由部署共享。重试和接管保留已固定的任务预算。
    Parameter(
        InferenceConfig,
        "generation_timeout_seconds",
        GLOBAL,
        STATIC,
        "生成调用及就绪探测超时, 也是重排和决策调用的默认超时",
        unit="s",
    ),
    Parameter(
        InferenceConfig,
        "generation_max_requests",
        GLOBAL,
        STATIC,
        "单次生成操作的请求次数上限, 也是重排和决策操作的默认上限",
    ),
    Parameter(
        InferenceConfig, "generation_model_context_window_tokens", GLOBAL, STATIC, "生成模型上下文窗口", unit="token"
    ),
    Parameter(InferenceConfig, "generation_request_budget", GLOBAL, STATIC, "生成端点的容量和估算规则"),
    Parameter(
        InferenceConfig, "generation_operation_budgets", GLOBAL, STATIC, "各已注册生成操作的预算。不得放宽部署限制"
    ),
    Parameter(
        InferenceConfig, "rerank_timeout_seconds", GLOBAL, STATIC, "重排调用超时。null 时沿用生成调用超时", unit="s"
    ),
    Parameter(
        InferenceConfig, "rerank_max_requests", GLOBAL, STATIC, "重排操作的请求次数上限。null 时沿用生成操作上限"
    ),
    Parameter(
        InferenceConfig,
        "rerank_context_window_tokens",
        GLOBAL,
        STATIC,
        "独立重排端点上下文窗口。须与预算同时配置",
        unit="token",
    ),
    Parameter(
        InferenceConfig,
        "rerank_request_budget",
        GLOBAL,
        STATIC,
        "独立重排端点预算。需配套模型和窗口。null 时不声明独立预算",
    ),
    Parameter(
        InferenceConfig, "decision_timeout_seconds", GLOBAL, STATIC, "决策调用超时。null 时沿用生成调用超时", unit="s"
    ),
    Parameter(
        InferenceConfig, "decision_max_requests", GLOBAL, STATIC, "决策操作的请求次数上限。null 时沿用生成操作上限"
    ),
    Parameter(
        InferenceConfig,
        "decision_context_window_tokens",
        GLOBAL,
        STATIC,
        "独立决策端点上下文窗口。须与预算同时配置",
        unit="token",
    ),
    Parameter(
        InferenceConfig,
        "decision_request_budget",
        GLOBAL,
        STATIC,
        "独立决策端点预算。需配套模型和窗口。null 时不声明独立预算",
    ),
    Parameter(
        InferenceConfig, "embedding_timeout_seconds", GLOBAL, STATIC, "Embedding 调用及 Topic Memory 写入超时", unit="s"
    ),
    Parameter(InferenceConfig, "embedding_batch_size", SERVER, STATIC, "单次 Embedding 调用的文本条数上限"),
    Parameter(
        InferenceConfig,
        "embedding_input_tokens_per_text_limit",
        GLOBAL,
        STATIC,
        "单条 Embedding 文本的输入 Token 上限。null 表示不单独限制每条文本",
        unit="token",
    ),
    Parameter(
        InferenceConfig,
        "embedding_input_tokens_per_batch_limit",
        GLOBAL,
        STATIC,
        "单批 Embedding 文本的输入 Token 上限。null 表示不按整批 Token 数限制",
        unit="token",
    ),
)


# 二、只读参数
READONLY_PARAMETERS: tuple[ReadOnly, ...] = (
    # 共享镜像在首次初始化时写入。处理模式和能力由原有维护流程一并更新。
    ReadOnly("database_kind", "server", "database.kind", "当前数据库后端类型", read_mode="mirror"),
    ReadOnly(
        "artifact_processing_supervisor_mode",
        "runtime",
        "pc_artifact_processing_schema.config_manifest.mode",
        "主库已登记的后台处理模式",
        read_mode="mirror",
    ),
    ReadOnly(
        "artifact_processing_families",
        "runtime",
        "pc_artifact_processing_schema.config_manifest.capabilities",
        "主库已登记的 Artifact 处理能力 (含自动推断后登记的能力)",
        read_mode="mirror",
    ),
    # 直接读取。实例配置标识和进程角色仅代表当前进程。
    ReadOnly(
        "config_id",
        "server",
        "POWERCONTEXT_SERVER_CONFIG_ID",
        "当前进程选用的实例配置标识。未指定时使用 default",
        read_mode="direct",
    ),
    ReadOnly(
        "artifact_processing_role",
        "runtime",
        "runtime.artifact_processing_role",
        "当前进程角色",
        read_mode="direct",
    ),
    ReadOnly(
        "embedding_profile",
        "inference",
        "pc_server_storage_profile.embedding_profile",
        "受管向量库已登记的完整向量空间声明",
        read_mode="direct",
    ),
)

# 以下四个 Runtime 旧名仅通过现有 normalize_processing_aliases 读取。
# schedule_seconds                      -> memory_schedule_seconds
# profile_max_concurrency               -> profile_max_workers
# artifact_processing_max_workers       -> topic_memory_max_workers
# artifact_processing_worker_timeout_seconds -> topic_memory_worker_timeout_seconds
#
# 旧 Memory 集合容量及压缩选项只保留原配置入口。memory_max_history_revisions
# 尚未确认运行时的使用位置。两类参数都不纳入可写清单。
# code.* 的启用开关、仓库、缓存目录和资源限制均由部署侧管理。不建立只读镜像。
# 数据库连接、认证与密钥、模型请求头和任意模型选项、隐私策略、主机路径、插件目录、
# 外部技能、队列后端与连接、Embedding 模型及请求设置等继续使用原入口。
# Gateway、Desktop 和已有业务表不属于这三个 Pydantic 配置模块的可写定义。
