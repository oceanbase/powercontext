/*
 * Copyright (c) 2026 OceanBase.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */
import overrides from '../data/contributors/annual-overrides-2026.json';
import type { AnnualKeyword, Contributor, Evidence } from './contributor-types';

// The keyword a contributor's card carries for the year. It is worked out from the titles, kinds and
// dates of their public records on every build, so profiles added by a refresh get one too and the
// reviewed snapshot needs no extra field. Several people may share a keyword; nicknames stay unique.

export const ANNUAL_YEAR = 2026;
/** Longer keywords would run into the seal on the card. */
export const KEYWORD_LIMIT = { zh: 8, en: 20 };

type Words = Omit<AnnualKeyword, 'year'>;
type Action = 'build' | 'fix' | 'report';
type Domain = {
  match: RegExp;
  icon: AnnualKeyword['icon'];
  /** `start` stands in for `build` while there are only a few records. */
  words: Record<Action, readonly [zh: string, en: string]> & { start?: readonly [zh: string, en: string] };
};

const FIRST_SPARK: Words = { zh: '最早点亮炉火', en: 'First Spark', icon: 'sparkle' };
const NEWCOMER: Words = { zh: '岁末添把新柴', en: 'Winter New Spark', icon: 'sparkle' };
const ALL_ROUND: Words = { zh: '哪里缺人补哪里', en: 'Fills Every Gap', icon: 'sparkle' };
const FOUND_AND_FIXED: Words = { zh: '自己发现自己修', en: 'Found It, Fixed It', icon: 'sparkle' };
const HANDS_ON: Words = { zh: '实干修补匠', en: 'Hands-On Fixer', icon: 'pine' };
const LANTERN: Words = { zh: '踩坑先帮人点灯', en: 'Early Bug Lantern', icon: 'sparkle' };

// Matched against a record's scope and title. The order settles ties, from the specific to the general.
const DOMAINS: readonly Domain[] = [
  {
    match: /\b(desktop|tauri)\b/,
    icon: 'pine',
    words: {
      build: ['桌面上触手可及', 'Right on the Desk'],
      fix: ['窗口边角打磨匠', 'Window Edge Polisher'],
      report: ['桌面试用领航员', 'Desktop Test Pilot'],
    },
  },
  {
    match: /\b(knowledge[- ]base|documents?|slides?|pdf|rag)\b/,
    icon: 'pine',
    words: {
      build: ['翻书找页不迷路', 'Sharp Page Finder'],
      fix: ['把散页重新装订', 'Loose-Page Binder'],
      report: ['书页夹缝寻宝人', 'Margin Note Hunter'],
    },
  },
  {
    match: /\b(gateway|proxy|inference|transport|responses)\b/,
    icon: 'snowflake',
    words: {
      build: ['不卡壳的信号塔', 'Steady Signal Relay'],
      fix: ['让请求一路畅通', 'Clear-Road Keeper'],
      report: ['信号断点侦察员', 'Dropped-Call Scout'],
    },
  },
  {
    match: /\b(eval|evaluation|benchmarks?|locomo|longmemeval)\b/,
    icon: 'snowflake',
    words: {
      build: ['拿实测数字说话', 'Proof by Benchmark'],
      fix: ['把尺子先校准', 'True-Ruler Tuner'],
      report: ['分数背后较真人', 'Score Double-Checker'],
    },
  },
  {
    match: /\b(migrations?|persistence|sqlite|seekdb|oceanbase|oceanseek|duckdb|postgres|pgvector|storage|database|db|schema|backup)\b/,
    icon: 'snowflake',
    words: {
      build: ['老数据稳稳搬家', 'Safe Data Crossing'],
      fix: ['数据搬家不丢件', 'No Row Left Behind'],
      report: ['老库体检记录员', 'Old Schema Checkup'],
    },
  },
  {
    match:
      /\b(integrations?|plugins?|mcp|dsh|pi|zcode|codex|opencode|openclaw|moltbot|hermes|kimi(-code)?|workbuddy|bub|claude(-code)?|dify|minimax|cindy|langchain|langgraph|pydantic|deepagents|antigravity|cursor|hooks?)\b/,
    icon: 'sparkle',
    words: {
      build: ['跨工具穿针引线', 'Cross-Agent Threader'],
      start: ['给工具搭座小桥', 'Little Bridge Maker'],
      fix: ['接头松了就拧紧', 'Loose-Plug Fixer'],
      report: ['替大家先试接头', 'First to Plug In'],
    },
  },
  {
    match: /\b(cli|install(er|ation)?|docker|helm|packag(e|ing)|windows|service|setup|init|config(uration)?|deploy(ment)?|env)\b/,
    icon: 'pine',
    words: {
      build: ['第一次启动就顺手', 'Smooth First Run'],
      fix: ['安装路上清障人', 'Install Path Clearer'],
      report: ['新机器开荒记', 'New Machine Diary'],
    },
  },
  {
    match: /\b(ci|e2e|tests?|release|observability|tracing|logging|metrics|deps|lint)\b/,
    icon: 'pine',
    words: {
      build: ['发版夜守灯人', 'Release Night Watch'],
      fix: ['红灯一盏盏修绿', 'Red-to-Green Fixer'],
      report: ['流水线听诊人', 'Pipeline Listener'],
    },
  },
  {
    match: /\b(dashboard|web|ui|console)\b/,
    icon: 'pine',
    words: {
      build: ['一眼就能看清楚', 'Clear at a Glance'],
      fix: ['界面毛边修剪师', 'UI Edge Trimmer'],
      report: ['按钮背后多看一眼', 'Second-Look Clicker'],
    },
  },
  {
    match: /\b(pc-mate|community|governance|contributors?)\b/,
    icon: 'sparkle',
    words: {
      build: ['社区热水续杯人', 'Community Warm-Up'],
      fix: ['邻里互助修理铺', 'Neighborly Fixer'],
      report: ['踩坑先帮人点灯', 'Early Bug Lantern'],
    },
  },
  {
    match: /\b(server|api|sdk|authz?|access|client|runtime|processing|http)\b/,
    icon: 'snowflake',
    words: {
      build: ['请求背后的掌柜', 'Behind Every Request'],
      fix: ['半夜不掉线的灯', 'Always-On Light'],
      report: ['接口细节挑刺人', 'API Detail Spotter'],
    },
  },
  {
    match:
      /\b(memory|memories|recall|context|sources?|artifacts?|experiences?|handoff|intelligence|dream|topic|search|rerank(er)?|embeddings?|retrieval|scopes?|agents?)\b/,
    icon: 'snowflake',
    words: {
      build: ['记忆深水区修路', 'Deep-Core Paving'],
      start: ['给记忆添块砖', 'Memory Bricklayer'],
      fix: ['让记忆不走样', 'True-to-Memory Fixer'],
      report: ['遗忘角落寻踪人', 'Lost Memory Tracker'],
    },
  },
  {
    match: /\b(docs?|blog|readme|rfcs?|website|site|examples?|tutorials?|guides?|typo)\b/,
    icon: 'pine',
    words: {
      build: ['把难懂的讲明白', 'Plain-Spoken Guide'],
      fix: ['错字断链都不放过', 'Every Link Mender'],
      report: ['替读者问出口', 'Voice of the Reader'],
    },
  },
];

const HOUSEKEEPING = /^(merge\b|resolve conflicts?)/;
// Scopes that name a kind of file rather than a part of the product.
const GENERAL = /^(docs?|rfcs?|zh|tests?|examples?|deps|blog)$/;

function action(records: readonly Evidence[]): Action {
  if (records.every((record) => record.kind === 'issue')) return 'report';
  const work = records.filter((record) => record.kind !== 'issue');
  const fixes = work.filter((record) => /^(fix|bug|hotfix|revert)\b|\bfix(es|ed)?\b/i.test(record.title)).length;
  return fixes > work.length / 2 ? 'fix' : 'build';
}

/**
 * How strongly each domain shows in the records, in the order of `DOMAINS`. The scope a title names,
 * as in `fix(desktop): ...`, says where the work was; only titles without a telling one are read in full.
 */
function strengths(records: readonly Evidence[]) {
  const scores = DOMAINS.map(() => 0);
  for (const record of records) {
    const title = record.title.toLowerCase().replaceAll('_', ' ');
    if (HOUSEKEEPING.test(title)) continue;
    const [, type = '', scope = '', rest = title] = /^\[?(\w+)\]?(?:\(([^)]*)\))?!?:\s*(.*)$/.exec(title) ?? [];
    const named = DOMAINS.findIndex((domain) => domain.match.test(scope));
    if (named >= 0 && !GENERAL.test(scope)) scores[named] += 2;
    else DOMAINS.forEach((domain, i) => (scores[i] += domain.match.test(rest) || domain.match.test(type) ? 1 : 0));
  }
  return scores;
}

/**
 * The keyword for one contributor, from their record history in any order. The same history always
 * gives the same keyword.
 */
export function annualKeyword(person: Pick<Contributor, 'serial' | 'since'>, history: readonly Evidence[]): AnnualKeyword {
  const inYear = (year: number) => history.filter((record) => record.date.startsWith(String(year)));
  const joined = Number(person.since.slice(0, 4));
  // Someone who left no record this year is credited for the year they did.
  const year = inYear(ANNUAL_YEAR).length ? ANNUAL_YEAR : joined;
  const chosen = (overrides as Record<string, Words | undefined>)[person.serial];
  if (chosen) return { year, ...chosen };
  if (year < ANNUAL_YEAR) return { year, ...FIRST_SPARK };

  const records = inYear(year);
  if (person.since >= `${year}-12` && records.length <= 3) return { year, ...NEWCOMER };

  const scores = strengths(records);
  const total = scores.reduce((sum, score) => sum + score, 0);
  const best = scores.indexOf(Math.max(...scores));
  if (!total) return { year, ...(action(records) === 'report' ? LANTERN : HANDS_ON) };
  if (records.length >= 20 && scores[best] / total < 0.24) return { year, ...ALL_ROUND };
  const kinds = new Set(records.map((record) => record.kind));
  if (records.length <= 4 && kinds.has('issue') && kinds.has('pull')) return { year, ...FOUND_AND_FIXED };
  const { icon, words } = DOMAINS[best];
  const did = action(records);
  const [zh, en] = did === 'build' && words.start && records.length <= 3 ? words.start : words[did];
  return { year, zh, en, icon };
}
