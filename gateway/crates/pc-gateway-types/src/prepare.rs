// Copyright (c) 2026 OceanBase.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

//! Plain prepared context and conversation capture contracts.

use serde::{Deserialize, Serialize};

/// 注入块的标准包裹标记（与 PC 的 `_MARKERS` 对齐）：
/// Gateway injects the returned content verbatim. The markers carry no authorization.
pub const PREPARED_CONTEXT_MARKER_BEGIN: &str = "BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1";
pub const PREPARED_CONTEXT_MARKER_END: &str = "END_POWERCONTEXT_PREPARED_CONTEXT_V1";

pub const PREPARED_CONTEXT_SCHEMA: &str = "powercontext.prepared-context.v1";

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PrepareContextRequest {
    pub scope_id: String,
    pub query: String,
    #[serde(default = "default_max_bytes")]
    pub max_bytes: u32,
    /// Include code evidence when preparing new context.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub include_code: bool,
    /// Requested recall families and limits.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub assembly: Option<ContextAssembly>,
}

/// 召回组合：限定家族和条目数。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ContextAssembly {
    pub sections: Vec<AssemblySection>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AssemblySection {
    pub family: String,
    pub limit: u32,
}

impl ContextAssembly {
    /// Preserve the Gateway's existing Atomic Memory recall selection.
    /// limit 可通过 PC_GATEWAY_ASSEMBLY_LIMIT 环境变量配置（默认 8，
    /// 不超过 Server 的 context_assembly_max_entries）。
    pub fn memory_only() -> Self {
        let limit = std::env::var("PC_GATEWAY_ASSEMBLY_LIMIT")
            .ok()
            .and_then(|v| v.parse().ok())
            .filter(|v| *v > 0 && *v <= 8)
            .unwrap_or(8);
        Self {
            sections: vec![AssemblySection {
                family: "memory".into(),
                limit,
            }],
        }
    }
}

fn default_max_bytes() -> u32 {
    8192
}

/// Plain prepared result; no reuse token or validity deadline.
pub type PrepareContextResult = PreparedContext;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PreparedContext {
    pub schema: String,
    /// ready 时为内容文本；empty 时为 None。
    pub status: String,
    pub content: Option<String>,
    pub content_bytes: u64,
}

impl PreparedContext {
    pub fn content(&self) -> Option<&str> {
        self.content.as_deref()
    }
}

/// 标准注入块：与 PC 的 `_MARKERS`/摘要校验对齐。
/// The wrapper is part of the final block checked by Core before it is returned.
pub fn wrap_prepared_block(content: &str) -> String {
    format!("{PREPARED_CONTEXT_MARKER_BEGIN}\n{content}\n{PREPARED_CONTEXT_MARKER_END}")
}

/// `POST /v1/sources/content/batch`（capture_content_sources）：
/// 一个回合的各段 Source 在一个事务内同步持久入库（Source journal），要么全部入库，要么都不入库；
/// 提取由 PC 后台异步完成。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CaptureContentSourcesRequest {
    pub scope_id: String,
    /// 按 journal 顺序排列的各段。
    pub sources: Vec<CaptureContentSource>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CaptureContentSource {
    /// Stable Source ID from the existing execution/session/turn identity and normalized content.
    pub source_id: String,
    /// 原始整合内容（≤200000 字符）。仅沉淀按部署模式可交付的内容。
    pub content: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub metadata: Option<serde_json::Value>,
}
