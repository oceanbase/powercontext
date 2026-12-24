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
  /** Roughly the share of all the project's records this domain takes. Work in a rare one says more about a person. */
  common: number;
  icon: AnnualKeyword['icon'];
  /** `start` stands in for `build` while there are only a few records. */
  words: Record<Action, readonly [zh: string, en: string]> & { start?: readonly [zh: string, en: string] };
};

const FIRST_SPARK: Words = { zh: '最早点亮炉火', en: 'First Spark', icon: 'sparkle' };
const NEWCOMER: Words = { zh: '岁末添把新柴', en: 'Winter New Spark', icon: 'sparkle' };
const ALL_ROUND: Words = { zh: '哪里缺人补哪里', en: 'Fills Every Gap', icon: 'sparkle' };
const FASTER: Words = { zh: '把等待磨短一截', en: 'Shaved the Wait', icon: 'snowflake' };
const FOUND_AND_FIXED: Words = { zh: '自己发现自己修', en: 'Found It, Fixed It', icon: 'sparkle' };
const HANDS_ON: Words = { zh: '实干修补匠', en: 'Hands-On Fixer', icon: 'pine' };
const LANTERN: Words = { zh: '踩坑先帮人点灯', en: 'Early Bug Lantern', icon: 'sparkle' };
const LEFT_A_NOTE: Words = { zh: '给社区递张纸条', en: 'Left a Good Note', icon: 'sparkle' };
const ADDED_A_HAND: Words = { zh: '亲手添上一笔', en: 'Made Their Mark', icon: 'pine' };

// Matched against a record's scope and title. The order settles ties, from the specific to the general.
const DOMAINS: readonly Domain[] = [
  {
    match: /\b(desktop|tauri)\b/,
    common: 0.07,
    icon: 'pine',
    words: {
      build: ['桌面上触手可及', 'Right on the Desk'],
      fix: ['窗口边角打磨匠', 'Window Edge Polisher'],
      report: ['桌面试用领航员', 'Desktop Test Pilot'],
    },
  },
  {
    match: /\b(knowledge[- ]base|documents?|slides?|pdf|rag)\b/,
    common: 0.02,
    icon: 'pine',
    words: {
      build: ['翻书找页不迷路', 'Sharp Page Finder'],
      fix: ['把散页重新装订', 'Loose-Page Binder'],
      report: ['书页夹缝寻宝人', 'Margin Note Hunter'],
    },
  },
  {
    match: /\b(gateway|proxy|inference|transport|responses)\b/,
    common: 0.08,
    icon: 'snowflake',
    words: {
      build: ['不卡壳的信号塔', 'Steady Signal Relay'],
      fix: ['让请求一路畅通', 'Clear-Road Keeper'],
      report: ['信号断点侦察员', 'Dropped-Call Scout'],
    },
  },
  {
    match: /\b(eval|evaluation|benchmarks?|locomo|longmemeval)\b/,
    common: 0.02,
    icon: 'snowflake',
    words: {
      build: ['拿实测数字说话', 'Proof by Benchmark'],
      fix: ['把尺子先校准', 'True-Ruler Tuner'],
      report: ['分数背后较真人', 'Score Double-Checker'],
    },
  },
  {
    match: /\b(migrations?|persistence|sqlite|seekdb|oceanbase|oceanseek|duckdb|postgres|pgvector|storage|database|db|schema|backup)\b/,
    common: 0.06,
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
    common: 0.19,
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
    common: 0.07,
    icon: 'pine',
    words: {
      build: ['第一次启动就顺手', 'Smooth First Run'],
      fix: ['安装路上清障人', 'Install Path Clearer'],
      report: ['新机器开荒记', 'New Machine Diary'],
    },
  },
  {
    match: /\b(releases?|changelog|version|publish(ing)?)\b/,
    common: 0.02,
    icon: 'pine',
    words: {
      build: ['发版夜守灯人', 'Release Night Watch'],
      fix: ['出发前再查一遍', 'Last Check Before Go'],
      report: ['新版本试吃员', 'First Taste Tester'],
    },
  },
  {
    match: /\b(rfcs?|proposal|propose|design|contracts?)\b/,
    common: 0.02,
    icon: 'sparkle',
    words: {
      build: ['动手前先画好图', 'Draws It First'],
      fix: ['把图纸改到合身', 'Redraws to Fit'],
      report: ['先问为什么的人', 'Asks Why First'],
    },
  },
  {
    match: /\b(ci|e2e|tests?|observability|tracing|logging|metrics|deps|lint)\b/,
    common: 0.09,
    icon: 'pine',
    words: {
      build: ['让绿灯一直亮着', 'Green Light Keeper'],
      fix: ['红灯一盏盏修绿', 'Red-to-Green Fixer'],
      report: ['流水线听诊人', 'Pipeline Listener'],
    },
  },
  {
    match: /\b(dashboard|web|ui|console)\b/,
    common: 0.02,
    icon: 'pine',
    words: {
      build: ['一眼就能看清楚', 'Clear at a Glance'],
      fix: ['界面毛边修剪师', 'UI Edge Trimmer'],
      report: ['按钮背后多看一眼', 'Second-Look Clicker'],
    },
  },
  {
    match: /\b(pc-mate|community|governance)\b/,
    common: 0.02,
    icon: 'sparkle',
    words: {
      build: ['社区热水续杯人', 'Community Warm-Up'],
      fix: ['邻里互助修理铺', 'Neighborly Fixer'],
      report: ['给社区递张纸条', 'Left a Good Note'],
    },
  },
  {
    match: /\b(server|api|sdk|authz?|access|client|runtime|processing|http)\b/,
    common: 0.09,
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
    common: 0.18,
    icon: 'snowflake',
    words: {
      build: ['记忆深水区修路', 'Deep-Core Paving'],
      start: ['给记忆添块砖', 'Memory Bricklayer'],
      fix: ['让记忆不走样', 'True-to-Memory Fixer'],
      report: ['遗忘角落寻踪人', 'Lost Memory Tracker'],
    },
  },
  {
    match: /\b(docs?|blog|readme|website|site|examples?|tutorials?|guides?|typo)\b/,
    common: 0.07,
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
// "Fixed" opens a title that reports a fix; elsewhere it mostly describes a thing, as in "fixed-size chunks".
const FIX = /^\[?(fix|bug|hotfix|revert)\b|\bfix(es)?\b|^(\w+(\([^)]*\))?!?:\s*)?fixed\b(?![- ](size|width|height|length|point|rate|interval|window)|-)/i;
// What an issue calls itself comes before the words it uses: a question may well mention a failure.
const OTHER_ISSUE = /^\[?(question|enhancement|feature|feat|docs?|rfc|discuss(ion)?|proposal|experiment)\b|^(how|what|why|when|where|which|who|can|could|is|are|does|do|should)\b|[?？]\s*$/i;
// "Error" alone may be the subject of an improvement, so it needs an occasion or the name of an exception.
const BUG =
  /\b(bugs?|crash(es|ed|ing)?|errors? (when|while|on|after|during)|\w+(error|exception)|fail(s|ed|ure|ures|ing)?|broken|regressions?|incorrect(ly)?|leaks?|hangs?)\b|报错|崩溃|失败|异常/i;
const reportsBug = ({ kind, title }: Evidence) => kind === 'issue' && !OTHER_ISSUE.test(title) && BUG.test(title);

function action(records: readonly Evidence[]): Action {
  if (records.every((record) => record.kind === 'issue')) return 'report';
  // A merge names the branch it came from, which says nothing about the kind of work.
  const work = records.filter((record) => record.kind !== 'issue' && !HOUSEKEEPING.test(record.title.toLowerCase()));
  const fixes = work.filter((record) => FIX.test(record.title)).length;
  return fixes > work.length / 2 ? 'fix' : 'build';
}

const PLAIN = new Set(['with', 'from', 'when', 'that', 'this', 'after', 'once', 'make', 'more', 'than', 'into', 'does', 'without']);
const terms = (title: string) =>
  new Set((title.toLowerCase().match(/[a-z][a-z0-9-]{3,}/g) ?? []).filter((word) => !PLAIN.has(word)));

/** Whether a fix answers a report of the same person: it came later, and it names the report or speaks of the same things. */
function fixedOwnReport(records: readonly Evidence[]) {
  const fixes = records.filter((record) => record.kind !== 'issue' && FIX.test(record.title));
  return records.some((report) => {
    if (report.kind !== 'issue') return false;
    const reported = terms(report.title);
    return fixes.some(
      ({ title, date }) =>
        date >= report.date &&
        (new RegExp(`#${report.id}\\b`).test(title) || [...terms(title)].filter((word) => reported.has(word)).length >= 2),
    );
  });
}

/**
 * How strongly each domain marks these records out, in the order of `DOMAINS`. The scope a title names,
 * as in `fix(desktop): ...`, says where the work was; only titles without a telling one are read in full.
 * A domain that everyone touches has to fill more of the records than one that few people work in.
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
  return scores.map((score, i) => score / Math.sqrt(DOMAINS[i].common));
}

/** Words for records that name no part of the product. Bugs and fixes are mentioned only where a title speaks of one. */
function general(records: readonly Evidence[]): Words {
  switch (action(records)) {
    case 'report':
      return records.some(reportsBug) ? LANTERN : LEFT_A_NOTE;
    case 'fix':
      return HANDS_ON;
    case 'build':
      return ADDED_A_HAND;
  }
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

  if (records.length <= 4 && fixedOwnReport(records)) return { year, ...FOUND_AND_FIXED };
  const work = records.filter((record) => record.kind !== 'issue');
  if (work.length >= 3 && work.filter((record) => /^perf\b/i.test(record.title)).length >= work.length / 3) return { year, ...FASTER };

  const scores = strengths(records);
  const best = scores.indexOf(Math.max(...scores));
  if (!scores[best]) return { year, ...general(records) };
  // Only someone whose work has no peak at all is described by its breadth.
  const [first, , third] = [...scores].sort((a, b) => b - a);
  if (records.length >= 20 && first < third * 1.1) return { year, ...ALL_ROUND };
  const { icon, words } = DOMAINS[best];
  const did = action(records);
  const [zh, en] = did === 'build' && words.start && records.length <= 3 ? words.start : words[did];
  return { year, zh, en, icon };
}
