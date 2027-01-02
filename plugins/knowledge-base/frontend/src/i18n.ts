/*
Copyright (c) 2026 OceanBase.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/
import type { CompareMode, CompareValidationError } from "./retrievalCompare";

export type Locale = "zh" | "en";
export const resolveLocale = (language?: string | null): Locale =>
  language?.toLowerCase().startsWith("en") ? "en" : "zh";

const zhModes = { fts: "全文检索", vector: "向量检索", hybrid: "混合检索" };
const zhShort = { fts: "全文", vector: "向量", hybrid: "混合" };
const ZH = {
  cardTitle: "检索测试",
  description:
    "选择当前空间内的知识库，检查哪些分块能回答你的问题；点击「对比」可并排查看全文、向量与混合检索的前 5 条结果。仅展示检索结果，不生成回答。",
  kbSelectLabel: "检索知识库",
  kbSelectPlaceholder: "选择知识库",
  queryLabel: "检索问题",
  queryPlaceholder: "例如：重启数据库前需要检查什么？",
  modeLabel: "检索方式",
  searchButton: "检索",
  compareButton: "对比",
  scopeLimitHint: "最多选择 20 个知识库；未选择时不会搜索其他知识库。",
  criteriaChangedNotice: "内容或检索条件已变化，请重新检索。",
  accessDeniedNotice: "访问权限已变更或登录失效，已清空先前的检索结果。",
  singleHitCount: (count: number) => `找到 ${count} 个相关分块`,
  singleNoMatches: "没有匹配结果，请调整关键词或知识库范围",
  singleEmptyPrompt: "输入问题，验证知识库的召回效果",
  documentFallback: "文档",
  locateChunk: "定位分块",
  manuallyModified: "人工修改",
  modeNames: zhModes,
  validation: (error: CompareValidationError) =>
    error.code === "blank_query"
      ? "请输入检索问题后再进行对比。"
      : error.code === "empty_scopes"
        ? "请至少选择一个知识库后再进行对比。"
        : `最多选择 ${error.max} 个知识库（当前已选 ${error.count} 个），请减少选择后再试。`,
  compare: {
    heading: "三路检索对比（每模式前 5 条）",
    topFiveHint: "按知识库、文档、版本与分块 ID 精确匹配跨模式重合，不跨模式比较原始分数。",
    statusLoading: "检索中",
    statusFailed: "检索失败",
    statusHits: (count: number) => `${count} 条`,
    noMatches: "无匹配结果",
    retryMode: (mode: CompareMode) => `重试${zhModes[mode]}`,
    allThreeBadge: "三路共有",
    sharedTwoBadge: "两路共有",
    exclusiveBadge: (mode: CompareMode) => `仅${zhModes[mode]}`,
    exclusiveWithheldNote: "全部三种模式检索成功后，才会标记某模式独占的结果。",
    summaryUnique: (count: number) => `去重分块 ${count}`,
    rankSummaryLabel: (mode: CompareMode, rank: number) => `${zhShort[mode]} #${rank}`,
  },
  reader: {
    accessDenied: "无权查看此文档",
    revisionUnavailableTitle: (revision: number) => `请求的文档版本 v${revision} 不可用`,
    chunkUnavailableTitle: (revision: number) => `无法在版本 v${revision} 中打开指定分块`,
    notLatest: "该版本或分块可能已被删除；系统不会自动打开最新版本，请返回或手动选择其他可用版本。",
  },
};

const enModes = { fts: "Full-text", vector: "Vector", hybrid: "Hybrid" };
const EN: typeof ZH = {
  cardTitle: "Retrieval test",
  description:
    "Select knowledge bases in this space to inspect matching chunks. Click Compare to see the top 5 full-text, vector, and hybrid results side by side. Results only, no generated answer.",
  kbSelectLabel: "Knowledge bases",
  kbSelectPlaceholder: "Select knowledge bases",
  queryLabel: "Question",
  queryPlaceholder: "e.g. What should be checked before restarting the database?",
  modeLabel: "Search mode",
  searchButton: "Search",
  compareButton: "Compare",
  scopeLimitHint: "Select at most 20 knowledge bases; an empty selection searches none.",
  criteriaChangedNotice: "Documents or search criteria changed. Run the search again.",
  accessDeniedNotice: "Access was denied or expired. Previous retrieval results have been cleared.",
  singleHitCount: (count) => `${count} matching ${count === 1 ? "chunk" : "chunks"}`,
  singleNoMatches: "No matching results. Adjust your question or selected knowledge bases.",
  singleEmptyPrompt: "Enter a question to test retrieval recall.",
  documentFallback: "Document",
  locateChunk: "Open chunk",
  manuallyModified: "Edited",
  modeNames: enModes,
  validation: (error) =>
    error.code === "blank_query"
      ? "Enter a question before comparing."
      : error.code === "empty_scopes"
        ? "Select at least one knowledge base before comparing."
        : `Select at most ${error.max} knowledge bases (${error.count} selected).`,
  compare: {
    heading: "Side-by-side comparison (top 5 per mode)",
    topFiveHint: "Overlap uses exact knowledge base, document, revision, and chunk identity; raw scores are never compared.",
    statusLoading: "Searching",
    statusFailed: "Failed",
    statusHits: (count) => `${count} ${count === 1 ? "hit" : "hits"}`,
    noMatches: "No matches",
    retryMode: (mode) => `Retry ${enModes[mode]}`,
    allThreeBadge: "All 3 modes",
    sharedTwoBadge: "2 modes",
    exclusiveBadge: (mode) => `${enModes[mode]} only`,
    exclusiveWithheldNote: "Exclusive labels are withheld until all three searches succeed.",
    summaryUnique: (count) => `${count} unique`,
    rankSummaryLabel: (mode, rank) => `${enModes[mode]} #${rank}`,
  },
  reader: {
    accessDenied: "You do not have permission to view this document.",
    revisionUnavailableTitle: (revision) => `Requested document revision v${revision} is unavailable`,
    chunkUnavailableTitle: (revision) => `Requested chunk is unavailable in revision v${revision}`,
    notLatest: "It may have been deleted. The latest revision was not opened automatically.",
  },
};

export const getRetrievalCopy = (locale: Locale) => (locale === "en" ? EN : ZH);
