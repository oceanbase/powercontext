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

export function resolveLocale(language?: string | null): Locale {
  return language?.toLowerCase().startsWith("en") ? "en" : "zh";
}

type RetrievalCopy = {
  cardTitle: string;
  description: string;
  kbSelectLabel: string;
  kbSelectPlaceholder: string;
  queryLabel: string;
  queryPlaceholder: string;
  modeLabel: string;
  searchButton: string;
  compareButton: string;
  scopeLimitHint: string;
  criteriaChangedNotice: string;
  accessDeniedNotice: string;
  singleHitCount: (count: number) => string;
  singleNoMatches: string;
  singleEmptyPrompt: string;
  documentFallback: string;
  locateChunk: string;
  manuallyModified: string;
  modeNames: Record<CompareMode, string>;
  modeShortNames: Record<CompareMode, string>;
  validation: (error: CompareValidationError) => string;
  compare: {
    heading: string;
    topFiveHint: string;
    searching: string;
    statusLoading: string;
    statusFailed: string;
    statusHits: (count: number) => string;
    noMatchesTitle: string;
    noMatchesDescription: string;
    retryMode: string;
    retryModeAria: (mode: CompareMode) => string;
    allThreeBadge: string;
    sharedTwoBadge: string;
    exclusiveBadge: (mode: CompareMode) => string;
    exclusiveWithheldNote: string;
    summaryUnique: (count: number) => string;
    summaryAllThree: (count: number) => string;
    summaryTwoModes: (count: number) => string;
    rankSummaryLabel: (mode: CompareMode, rank: number) => string;
  };
  reader: {
    accessDenied: string;
    unauthorized: string;
    revisionUnavailableTitle: (revision: number) => string;
    revisionUnavailableDescription: string;
    chunkUnavailableTitle: (revision: number) => string;
    chunkUnavailableDescription: string;
    revisionUnavailableOption: (revision: number) => string;
  };
};

const ZH: RetrievalCopy = {
  cardTitle: "检索测试",
  description: "选择当前空间内的知识库，检查哪些分块能回答你的问题；可单模式检索，或点击「对比」并排比较全文、向量与混合检索前 5 条结果。仅展示检索结果，不生成回答。",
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
  singleHitCount: (count) => `找到 ${count} 个相关分块`,
  singleNoMatches: "没有匹配结果，请调整关键词或知识库范围",
  singleEmptyPrompt: "输入问题，验证知识库的召回效果",
  documentFallback: "文档",
  locateChunk: "定位分块",
  manuallyModified: "人工修改",
  modeNames: {
    fts: "全文检索",
    vector: "向量检索",
    hybrid: "混合检索",
  },
  modeShortNames: {
    fts: "全文",
    vector: "向量",
    hybrid: "混合",
  },
  validation: (error) => {
    if (error.code === "blank_query") return "请输入检索问题后再进行对比。";
    if (error.code === "empty_scopes") return "请至少选择一个知识库后再进行对比。";
    return `最多选择 ${error.max} 个知识库（当前已选 ${error.count} 个），请减少选择后再试。`;
  },
  compare: {
    heading: "三路检索对比（每模式前 5 条）",
    topFiveHint: "按知识库、文档、版本与分块 ID 精确匹配跨模式重合，不跨模式比较原始分数。",
    searching: "正在检索前 5 条结果…",
    statusLoading: "检索中",
    statusFailed: "检索失败",
    statusHits: (count) => `${count} 条`,
    noMatchesTitle: "无匹配结果",
    noMatchesDescription: "该检索方式未命中相关分块",
    retryMode: "重试此模式",
    retryModeAria: (mode) => `重试${ZH.modeNames[mode]}`,
    allThreeBadge: "三路共有",
    sharedTwoBadge: "两路共有",
    exclusiveBadge: (mode) => `仅${ZH.modeNames[mode]}`,
    exclusiveWithheldNote: "全部三种模式检索成功后，才会标记某模式独占的结果。",
    summaryUnique: (count) => `去重分块 ${count}`,
    summaryAllThree: (count) => `三路共有 ${count}`,
    summaryTwoModes: (count) => `两路共有 ${count}`,
    rankSummaryLabel: (mode, rank) => `${ZH.modeShortNames[mode]} #${rank}`,
  },
  reader: {
    accessDenied: "无权查看此文档",
    unauthorized: "登录已失效或无权查看此文档",
    revisionUnavailableTitle: (revision) => `请求的文档版本 v${revision} 不可用`,
    revisionUnavailableDescription: "该版本可能已被删除或移除；系统不会自动打开最新版本，请返回或手动选择其他可用版本。",
    chunkUnavailableTitle: (revision) => `无法在版本 v${revision} 中打开指定分块`,
    chunkUnavailableDescription: "该分块在所请求版本中不可用；系统不会自动切换到最新版本。",
    revisionUnavailableOption: (revision) => `v${revision} · 不可用`,
  },
};

const EN: RetrievalCopy = {
  cardTitle: "Retrieval test",
  description:
    "Select knowledge bases in this space to inspect matching chunks. Run a single-mode search or click Compare to inspect the top 5 results from full-text, vector, and hybrid search side by side. Results only, no generated answer.",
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
  modeNames: {
    fts: "Full-text",
    vector: "Vector",
    hybrid: "Hybrid",
  },
  modeShortNames: {
    fts: "FTS",
    vector: "Vector",
    hybrid: "Hybrid",
  },
  validation: (error) => {
    if (error.code === "blank_query") return "Enter a question before comparing.";
    if (error.code === "empty_scopes") return "Select at least one knowledge base before comparing.";
    return `Select at most ${error.max} knowledge bases (${error.count} selected).`;
  },
  compare: {
    heading: "Side-by-side comparison (top 5 per mode)",
    topFiveHint:
      "Matches across modes use exact knowledge base, document, revision, and chunk identity without comparing raw scores.",
    searching: "Searching top 5 results...",
    statusLoading: "Searching",
    statusFailed: "Failed",
    statusHits: (count) => `${count} ${count === 1 ? "hit" : "hits"}`,
    noMatchesTitle: "No matches",
    noMatchesDescription: "No matching chunks were returned in this mode.",
    retryMode: "Retry mode",
    retryModeAria: (mode) => `Retry ${EN.modeNames[mode]}`,
    allThreeBadge: "All 3 modes",
    sharedTwoBadge: "2 modes",
    exclusiveBadge: (mode) => `${EN.modeNames[mode]} only`,
    exclusiveWithheldNote: "Exclusive labels are withheld until all three searches succeed.",
    summaryUnique: (count) => `${count} unique`,
    summaryAllThree: (count) => `All 3: ${count}`,
    summaryTwoModes: (count) => `2 modes: ${count}`,
    rankSummaryLabel: (mode, rank) => `${EN.modeShortNames[mode]} #${rank}`,
  },
  reader: {
    accessDenied: "You do not have permission to view this document.",
    unauthorized: "Your session expired or you do not have permission to view this document.",
    revisionUnavailableTitle: (revision) => `Requested document revision v${revision} is unavailable`,
    revisionUnavailableDescription:
      "This revision may have been deleted or removed. The latest revision was not opened automatically.",
    chunkUnavailableTitle: (revision) => `Requested chunk is unavailable in revision v${revision}`,
    chunkUnavailableDescription:
      "This chunk could not be found in the requested revision. The latest revision was not opened automatically.",
    revisionUnavailableOption: (revision) => `v${revision} · Unavailable`,
  },
};

export function getRetrievalCopy(locale: Locale): RetrievalCopy {
  return locale === "en" ? EN : ZH;
}
