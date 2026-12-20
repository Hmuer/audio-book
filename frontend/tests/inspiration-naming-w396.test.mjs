/**
 * W396 灵感「起名」标签（对接 W393 起名 API 合同）。
 * 纯 node：`node --test tests/inspiration-naming-w396.test.mjs`
 *
 * 后端合同（冻结，字段名不改）：
 *   GET  /api/naming/kinds
 *     -> {items:[{kind,label,valid_filters:[...],quality_tier:'core'|'trial',available_count,
 *                 filter_options:{gender?:[...],era?:[...],tone?:[...]}}]}
 *   POST /api/naming/generate
 *     body {kind,count,gender?,era?,tone?,surname?,length?,exclude?:string[],seed?}
 *     -> {candidates:[{name,pinyin,tone_pattern?,gender?,era?,tone[],length,tags[],source{bank,license},score,why,polyphone?}],
 *         seed,naming_version,quality_tier}
 * 本单不写库、不付费、不调用 ledger。
 */
import { deepStrictEqual, ok, strictEqual } from 'node:assert';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

const PAGE = new URL('../src/components/InspirationPage.tsx', import.meta.url);
const TAB = new URL('../src/components/NamingTab.tsx', import.meta.url);
const LIB = new URL('../src/lib/naming.ts', import.meta.url);
const API = new URL('../src/lib/api.ts', import.meta.url);
const read = u => readFileSync(u, 'utf8');

// ---------------- 镜像：lib/naming.ts 的纯函数 ----------------
const NAMING_FILTER_ORDER = ['gender', 'era', 'tone', 'surname', 'length'];
const NAMING_COUNT_OPTIONS = [10, 20, 30];
const NAMING_TRIAL_TEXT = '试运行';
const NAMING_COPIED_TEXT = '已复制';
const NAMING_AVAILABLE_CAP = 20000;
const NAMING_AVAILABLE_CAP_TEXT = '候选充足';
const NAMING_INTERNAL_TAGS = ['polyphone', 'used_name_avoided'];
const NAMING_INTERNAL_TAG_RE = /^(?:era|tone|gender|kind|length):/i;
const NAMING_DEFAULT_LENGTH_RANGE = [2, 10];
const NAMING_UNREADY_TITLE = '起名服务未就绪';
const NAMING_UNREADY_DESC = '起名接口尚未上线或当前不可用；部署后刷新页面即可使用。';
const NAMING_GENDER_OPTIONS = [
  { value: '', label: '不限' },
  { value: 'male', label: '男' },
  { value: 'female', label: '女' },
];
const NAMING_ERA_OPTIONS = [
  { value: '', label: '不限' },
  { value: 'modern', label: '现代' },
  { value: 'ancient', label: '古代' },
  { value: 'xianxia', label: '仙侠' },
];

function namingGenderLabel(v) {
  const s = String(v ?? '').trim();
  if (!s) return '';
  const low = s.toLowerCase();
  if (low === 'male') return '男';
  if (low === 'female') return '女';
  if (low === 'unknown') return '';
  return s;
}
function namingEraLabel(v) {
  const s = String(v ?? '').trim();
  if (!s) return '';
  const low = s.toLowerCase();
  if (low === 'modern') return '现代';
  if (low === 'ancient') return '古风';
  if (low === 'xianxia') return '仙侠';
  return s;
}
function namingTrial(tier) {
  return String(tier ?? '').trim().toLowerCase() === 'trial';
}
function namingFilterChoices(kind, key) {
  if (key !== 'gender' && key !== 'era' && key !== 'tone') return [];
  const raw = kind?.filter_options;
  if (!raw || typeof raw !== 'object') return [];
  const arr = raw[key];
  if (!Array.isArray(arr)) return [];
  const out = [];
  for (const x of arr) {
    const s = String(x ?? '').trim();
    if (s && !out.includes(s)) out.push(s);
  }
  return out;
}
function namingFilterOptions(kind, key) {
  if (key === 'gender' || key === 'era' || key === 'tone') {
    const choices = namingFilterChoices(kind, key);
    if (choices.length) {
      return [{ value: '', label: '不限' }, ...choices.map(v => ({ value: v, label: v }))];
    }
    if (key === 'gender') return NAMING_GENDER_OPTIONS;
    if (key === 'era') return NAMING_ERA_OPTIONS;
    return null;
  }
  return null;
}
function namingAvailabilityText(count) {
  if (typeof count !== 'number' || !Number.isFinite(count)) return '';
  if (count >= NAMING_AVAILABLE_CAP) return NAMING_AVAILABLE_CAP_TEXT;
  return `可用 ${count} 个`;
}
function namingLengthRange(kind) {
  const raw = kind?.length_range;
  if (Array.isArray(raw) && raw.length === 2) {
    const lo = Number(raw[0]);
    const hi = Number(raw[1]);
    if (Number.isInteger(lo) && Number.isInteger(hi) && lo >= 1 && hi >= lo) return [lo, hi];
  }
  return [NAMING_DEFAULT_LENGTH_RANGE[0], NAMING_DEFAULT_LENGTH_RANGE[1]];
}
function namingLengthRuleText(range) {
  return range[0] === range[1] ? `字数只能是 ${range[0]} 字` : `字数需为 ${range[0]}–${range[1]} 的整数`;
}
function namingLengthInvalid(raw, range) {
  const s = String(raw ?? '').trim();
  if (!s) return false;
  const n = Number(s);
  return !(Number.isInteger(n) && n >= range[0] && n <= range[1]);
}
function namingFilterKeys(validFilters) {
  const arr = Array.isArray(validFilters) ? validFilters : [];
  const found = new Set();
  for (const x of arr) {
    if (typeof x === 'string') found.add(x.trim());
    else if (x && typeof x === 'object') {
      const k = typeof x.key === 'string' ? x.key : (typeof x.name === 'string' ? x.name : '');
      if (k) found.add(k.trim());
    }
  }
  return NAMING_FILTER_ORDER.filter(k => found.has(k));
}
function buildNamingGenerateBody(input) {
  const body = { kind: String(input.kind ?? '').trim(), count: Number(input.count) };
  const valid = namingFilterKeys(input.validFilters);
  const filters = input.filters ?? {};
  for (const key of valid) {
    const raw = filters[key];
    if (raw == null) continue;
    const value = String(raw).trim();
    if (!value) continue;
    if (key === 'length') {
      const n = Number(value);
      if (Number.isInteger(n) && n >= 2 && n <= 10) body.length = n;
      continue;
    }
    body[key] = value;
  }
  const exclude = [];
  for (const x of Array.isArray(input.exclude) ? input.exclude : []) {
    const s = String(x ?? '').trim();
    if (s && !exclude.includes(s)) exclude.push(s);
  }
  if (exclude.length) body.exclude = exclude;
  if (typeof input.seed === 'number' && Number.isFinite(input.seed)) body.seed = input.seed;
  return body;
}
function namingCandidatesOf(resp) {
  const arr = resp?.candidates;
  if (!Array.isArray(arr)) return [];
  const out = [];
  for (const c of arr) {
    if (!c || typeof c !== 'object') continue;
    const name = String(c.name ?? '').trim();
    if (!name) continue;
    out.push({ ...c, name });
  }
  return out;
}
function namingCandidateTags(c) {
  const out = [];
  const add = v => {
    const s = String(v ?? '').trim();
    if (s && !out.includes(s)) out.push(s);
  };
  add(namingGenderLabel(c?.gender));
  add(namingEraLabel(c?.era));
  const tones = Array.isArray(c?.tone) ? c.tone : (typeof c?.tone === 'string' ? [c.tone] : []);
  for (const t of tones) add(t);
  const tags = Array.isArray(c?.tags) ? c.tags : (typeof c?.tags === 'string' ? [c.tags] : []);
  const internal = new Set(NAMING_INTERNAL_TAGS.map(x => x.toLowerCase()));
  for (const t of tags) {
    const s = String(t ?? '').trim();
    if (!s || internal.has(s.toLowerCase()) || NAMING_INTERNAL_TAG_RE.test(s)) continue;
    add(s);
  }
  return out;
}
function namingSourceLine(c) {
  const s = c?.source;
  if (!s || typeof s !== 'object') return '';
  const str = v => (typeof v === 'string' ? v.trim() : '');
  const bank = str(s.bank);
  const book = str(s.book);
  const line = str(s.line) || str(s.quote);
  const license = str(s.license);
  const type = `${str(s.type)} ${str(s.kind)} ${str(s.category)}`.trim();
  const marker = `${bank} ${type}`;
  if (/词根|root|fantasy|self-built|internal|builtin|corpus|语料|权重|模板/i.test(marker)) return '';
  const poetry = !!book || !!line
    || /诗词|唐诗|宋诗|宋词|唐词|五代词|词牌|词选|诗经|楚辞|论语|周易|古文|典籍|乐府|诗|poetry|shijing|chuci|tangshi|songci|poem/i.test(marker)
    || ['poem', 'poetry', 'shi', 'ci'].includes(type.toLowerCase());
  if (!poetry) return '';
  const body = [bank, book, line ? `「${line}」` : ''].filter(Boolean).join(' · ');
  if (!body) return '';
  return license ? `出处：${body}（${license}）` : `出处：${body}`;
}
function sortLockedFirst(list, lockedNames) {
  const set = new Set();
  for (const n of lockedNames) set.add(String(n));
  return list
    .map((item, index) => ({ item, index }))
    .sort((a, b) => (Number(set.has(b.item.name)) - Number(set.has(a.item.name))) || (a.index - b.index))
    .map(x => x.item);
}
function mergeLockedCandidates(locked, fresh, count) {
  const out = [];
  const seen = new Set();
  const max = Number.isFinite(Number(count)) ? Number(count) : 0;
  for (const c of [...locked, ...fresh]) {
    if (!c || typeof c.name !== 'string' || !c.name) continue;
    if (seen.has(c.name)) continue;
    seen.add(c.name);
    out.push(c);
    if (max > 0 && out.length >= max) break;
  }
  return out;
}
function isNamingUnavailable(e) {
  const status = Number(e?.status);
  if (status === 404 || status === 405 || status === 501) return true;
  const msg = String(e?.message ?? e ?? '');
  return /HTTP (404|405|501)\b/.test(msg) || /Not Found/i.test(msg);
}

// 真实后端响应形状示例（按 W393 合同）
const KIND_P = {
  kind: 'P', label: '人名', valid_filters: ['gender', 'era', 'tone', 'surname', 'length'],
  quality_tier: 'core', available_count: 20000,
  length_range: [2, 3],
  filter_options: {
    gender: ['男', '女', '中性'],
    era: ['古风', '现代', '民国'],
    tone: ['清冷', '温润', '锋利', '沉稳', '灵动'],
  },
};
const KIND_SECT = {
  kind: 'SECT', label: '宗门/门派', valid_filters: ['era', 'tone', 'length'],
  quality_tier: 'core', available_count: 130,
  length_range: [2, 4],
  filter_options: { era: ['古风', '现代', '民国'], tone: ['正道', '邪道', '中立', '隐世'] },
};
const KIND_BEAST = {
  kind: 'BEAST', label: '妖兽/怪兽', valid_filters: ['tone', 'length'],
  quality_tier: 'core', available_count: 20000,
  length_range: [3, 4],
  filter_options: { tone: ['火', '冰', '雷', '风', '土', '毒', '光', '暗', '水', '金', '木'] },
};
const KIND_WORK = {
  kind: 'WORK', label: '书名/剧名', valid_filters: ['tone', 'length'],
  quality_tier: 'trial', available_count: 90,
  length_range: [4, 4],
  filter_options: { tone: ['热血', '悬疑', '甜宠', '虐', '爽'] },
};
// 旧后端：没有 filter_options（W396 原合同）
const KIND_OLD = { kind: 'P', label: '人名', valid_filters: ['gender', 'era', 'tone', 'surname', 'length'], quality_tier: 'core', available_count: 820 };
const CANDIDATE = {
  name: '沈砚', pinyin: 'shěn yàn', tone_pattern: '3-4', gender: 'male', era: 'ancient',
  tone: ['清冷', '隐忍'], length: 2, tags: ['古风'], source: { bank: 'self-built', license: 'internal' },
  score: 0.82, why: '用字来自古名高频区', polyphone: false,
};

// ================= 1. 灵感页标签 =================
test('W396-1：灵感页标签顺序 灵感库|需求地图|起名|来源管理|运行记录；默认仍是灵感库', () => {
  const insp = read(PAGE);
  ok(/type TabKey = 'library' \| 'demand-map' \| 'naming' \| 'sources' \| 'runs'/.test(insp), 'TabKey 含 naming');
  ok(/\{ key: 'library', label: '灵感库' \}[\s\S]*?\{ key: 'demand-map', label: '需求地图' \}[\s\S]*?\{ key: 'naming', label: '起名' \}[\s\S]*?\{ key: 'sources', label: '来源管理' \}[\s\S]*?\{ key: 'runs', label: '运行记录' \}/.test(insp),
    '标签顺序：灵感库 / 需求地图 / 起名 / 来源管理 / 运行记录');
  ok(/import NamingTab from '@\/components\/NamingTab'/.test(insp), '导入 NamingTab');
  ok(/tab === 'naming' && <NamingTab push=\{push\} reloadSignal=\{reloadSignal\} \/>/.test(insp), '起名标签渲染 NamingTab');
  ok(/tab-indicator shrink-0 whitespace-nowrap/.test(insp), '标签不换行（390 窄屏 5 个标签时靠外层横向滚动，不竖排）');
  ok(/initialTab === 'demand-map' \? 'demand-map' : 'library'/.test(insp), '#/demand-map 与 #/inspiration 路由行为不变（默认灵感库）');
  ok(/\{tab === 'demand-map' && <DemandMapPage embedded \/>\}/.test(insp), '需求地图标签保留');
});

// ================= 2. API 契约 =================
test('W396-2：api.ts 只加 kinds(GET) 与 generate(POST)；起名 tab 不调 ledger/不写库', () => {
  const apiSrc = read(API);
  ok(/namingKinds: \(\) => _fetch<NamingKindsResp>\('\/api\/naming\/kinds'\)/.test(apiSrc), 'GET /api/naming/kinds');
  ok(/namingGenerate: \(body: NamingGenerateReq\) =>[\s\S]{0,160}\/api\/naming\/generate', \{ method: 'POST', body: JSON\.stringify\(body\) \}\)/.test(apiSrc),
    'POST /api/naming/generate');
  ok(/import type \{ NamingGenerateReq, NamingGenerateResp, NamingKindsResp \} from '\.\/naming'/.test(apiSrc), '类型来自 lib/naming.ts');
  const tab = read(TAB);
  ok(!/\/api\/naming\/ledger/.test(tab), '本单不调用 ledger');
  ok(!/name_ledger|fetch\(/.test(tab), '组件不直接发裸请求（统一走 api）');
});

// ================= 3. 筛选随 kind 动态 =================
test('W396-3：只渲染 valid_filters 里有的项（固定顺序、未知项忽略、兼容对象元素）', () => {
  deepStrictEqual(namingFilterKeys(KIND_P.valid_filters), ['gender', 'era', 'tone', 'surname', 'length']);
  deepStrictEqual(namingFilterKeys(KIND_SECT.valid_filters), ['era', 'tone', 'length'], '宗门按年代/气质/字数（真实 W393）');
  deepStrictEqual(namingFilterKeys(KIND_BEAST.valid_filters), ['tone', 'length'], '妖兽按气质/字数');
  deepStrictEqual(namingFilterKeys(KIND_WORK.valid_filters), ['tone', 'length'], '书名按气质/字数');
  deepStrictEqual(namingFilterKeys(['surname', 'unknown', 'gender']), ['gender', 'surname'], '顺序固定 + 未知项忽略');
  deepStrictEqual(namingFilterKeys([{ key: 'era' }, { name: 'tone' }, 'x']), ['era', 'tone'], '容忍对象元素');
  deepStrictEqual(namingFilterKeys(undefined), []);
  deepStrictEqual(namingFilterKeys('gender'), []);
  deepStrictEqual(namingFilterKeys([null, 3, '', 'gender']), ['gender']);
  ok(namingFilterOptions(KIND_OLD, 'gender') === NAMING_GENDER_OPTIONS, '无 filter_options 时性别回退旧下拉');
  ok(namingFilterOptions(KIND_OLD, 'era') === NAMING_ERA_OPTIONS, '无 filter_options 时年代回退旧下拉');
  strictEqual(namingFilterOptions(KIND_OLD, 'tone'), null, '无 filter_options 时气质退回输入框（兼容旧后端）');
  strictEqual(namingFilterOptions(KIND_P, 'surname'), null, '姓氏始终输入框');
  strictEqual(namingFilterOptions(KIND_P, 'length'), null, '字数始终输入框');
});

test('W396-3：NamingTab 按 filterKeys.map 渲染筛选控件，不渲染无效项、不写「暂不支持」', () => {
  const tab = read(TAB);
  ok(/namingFilterKeys\(activeKind\?\.valid_filters\)/.test(tab), 'filterKeys 来自当前 kind 的 valid_filters');
  ok(/filterKeys\.map\(key =>/.test(tab), '逐项渲染');
  const zone = tab.slice(tab.indexOf('filterKeys.map('), tab.indexOf('data-naming-kind-meta'));
  ok((zone.match(/data-naming-filter=/g) || []).length === 2, '两种控件（select/input）都在 filterKeys.map 内部');
  ok(!/data-naming-filter="gender"/.test(tab) && !/data-naming-filter="era"/.test(tab), '不固定铺开性别/年代');
  ok(!/暂不支持/.test(tab), '不显示「暂不支持」提示');
  ok(/filterKeys\.length > 0 && \(/.test(tab), '没有有效筛选项时不渲染空筛选行');
  ok(/const options = namingFilterOptions\(activeKind, key\);/.test(tab), '选项由当前 kind 的 filter_options 决定');
  ok(/className="input !py-1\.5 !px-2\.5 text-\[12px\] w-auto"/.test(tab), '枚举筛选项（含后端给词表的 tone）用 select（.input）');
  ok(/className=\{`input-base !py-1\.5 !px-2\.5 text-\[12px\] \$\{width\}`\}/.test(tab), '输入框筛选项（姓氏/字数/无词表的 tone）用 input-base（不带下拉箭头）');
});

// ================= 3b. W395：filter_options 驱动枚举 =================
test('W395-1：gender/era/tone 用后端 filter_options（中文规范值）；tone 词表按 kind；无字段回退', () => {
  // P：性别/年代固定词 + P 专属气质词表
  deepStrictEqual(namingFilterOptions(KIND_P, 'gender'), [
    { value: '', label: '不限' }, { value: '男', label: '男' }, { value: '女', label: '女' }, { value: '中性', label: '中性' },
  ]);
  deepStrictEqual(namingFilterOptions(KIND_P, 'era'), [
    { value: '', label: '不限' }, { value: '古风', label: '古风' }, { value: '现代', label: '现代' }, { value: '民国', label: '民国' },
  ]);
  deepStrictEqual(namingFilterOptions(KIND_P, 'tone'), [
    { value: '', label: '不限' }, { value: '清冷', label: '清冷' }, { value: '温润', label: '温润' },
    { value: '锋利', label: '锋利' }, { value: '沉稳', label: '沉稳' }, { value: '灵动', label: '灵动' },
  ]);
  // 气质词表随 kind
  deepStrictEqual(namingFilterChoices(KIND_SECT, 'tone'), ['正道', '邪道', '中立', '隐世']);
  deepStrictEqual(namingFilterOptions(KIND_SECT, 'tone').map(o => o.value), ['', '正道', '邪道', '中立', '隐世']);
  deepStrictEqual(namingFilterChoices(KIND_BEAST, 'tone'), ['火', '冰', '雷', '风', '土', '毒', '光', '暗', '水', '金', '木']);
  deepStrictEqual(namingFilterOptions(KIND_BEAST, 'tone').map(o => o.label), ['不限', '火', '冰', '雷', '风', '土', '毒', '光', '暗', '水', '金', '木']);
  deepStrictEqual(namingFilterChoices(KIND_WORK, 'tone'), ['热血', '悬疑', '甜宠', '虐', '爽']);
  // 气质词表互不相同（防写死一套通用词）
  strictEqual(namingFilterOptions(KIND_SECT, 'tone')[1].value !== namingFilterOptions(KIND_P, 'tone')[1].value, true);
  strictEqual(namingFilterOptions(KIND_P, 'tone')[1].value !== namingFilterOptions(KIND_BEAST, 'tone')[1].value, true);
  // 清洗：去空/trim/去重，保持后端顺序
  deepStrictEqual(namingFilterChoices({ kind: 'P', filter_options: { tone: [' 清冷 ', '清冷', '', '  ', '温润'] } }, 'tone'), ['清冷', '温润']);
  deepStrictEqual(namingFilterChoices({ kind: 'P', filter_options: { tone: [] } }, 'tone'), []);
  deepStrictEqual(namingFilterChoices({ kind: 'P', filter_options: null }, 'tone'), []);
  deepStrictEqual(namingFilterChoices(null, 'tone'), []);
  strictEqual(namingFilterOptions({ kind: 'P', filter_options: { tone: [] } }, 'tone'), null, '空词表退回输入框');
  deepStrictEqual(namingFilterOptions({ kind: 'P', filter_options: { gender: [] } }, 'gender'), NAMING_GENDER_OPTIONS, '空 gender 回退旧下拉');
  deepStrictEqual(namingFilterOptions({ kind: 'P', filter_options: { era: 'not-array' } }, 'era'), NAMING_ERA_OPTIONS, '非数组回退旧下拉');
  // 旧后端（无 filter_options）兼容
  strictEqual(namingFilterOptions(KIND_OLD, 'tone'), null, '旧后端 tone 仍输入框');
  deepStrictEqual(namingFilterOptions(KIND_OLD, 'gender'), NAMING_GENDER_OPTIONS);
  deepStrictEqual(namingFilterOptions(KIND_OLD, 'era'), NAMING_ERA_OPTIONS);
  // 源码：后端下发优先，lib 不写死气质词表
  const libSrc = read(LIB);
  const tab = read(TAB);
  ok(/filter_options\?:/.test(libSrc), 'NamingKind 类型含 filter_options');
  ok(/function namingFilterChoices/.test(libSrc));
  ok(/namingFilterChoices\(kind, key\)/.test(libSrc), 'namingFilterOptions 内部先取 filter_options');
  ok(/namingFilterOptions\(activeKind, key\)/.test(tab), '组件把当前 kind 传给选项函数');
  ok(!/清冷|温润|正道|悬疑/.test(libSrc), 'lib 不写死任何气质词表（全部来自接口）');
});

test('W395-1：选中中文规范值原样发请求；英文别名也原样透传（兼容旧后端）', () => {
  deepStrictEqual(buildNamingGenerateBody({
    kind: 'P', count: 10, validFilters: KIND_P.valid_filters,
    filters: { gender: '女', era: '古风', tone: '清冷', surname: '林', length: '3' },
  }), { kind: 'P', count: 10, gender: '女', era: '古风', tone: '清冷', surname: '林', length: 3 }, '中文规范值原样发送');
  deepStrictEqual(buildNamingGenerateBody({
    kind: 'P', count: 10, validFilters: KIND_P.valid_filters,
    filters: { gender: 'female', era: 'ancient', tone: '温润', surname: '', length: '' },
  }), { kind: 'P', count: 10, gender: 'female', era: 'ancient', tone: '温润' }, '旧下拉的英文别名不硬转');
  deepStrictEqual(buildNamingGenerateBody({
    kind: 'SECT', count: 10, validFilters: KIND_SECT.valid_filters,
    filters: { gender: '女', era: '古风', tone: '正道', surname: '林', length: '3' },
  }), { kind: 'SECT', count: 10, era: '古风', tone: '正道', length: 3 }, 'SECT 只带 era/tone/length（不发 gender/surname）');
  deepStrictEqual(buildNamingGenerateBody({
    kind: 'BEAST', count: 10, validFilters: KIND_BEAST.valid_filters,
    filters: { era: '古风', tone: '火', surname: '林', length: '3' },
  }), { kind: 'BEAST', count: 10, tone: '火', length: 3 }, 'BEAST 只带 tone/length');
});

// ================= 4. 数量与固定操作栏 =================
test('W396-4：数量固定 10/20/30；筛选条下方固定操作栏为 数量→换一批→已锁定 N', () => {
  deepStrictEqual(NAMING_COUNT_OPTIONS, [10, 20, 30]);
  const tab = read(TAB);
  ok(/NAMING_COUNT_OPTIONS\.map\(n =>/.test(tab), '数量按钮来自固定常量');
  const libSrc = read(LIB);
  ok(/export const NAMING_COUNT_OPTIONS = \[10, 20, 30\]/.test(libSrc), 'lib 里数量固定 10/20/30');
  const iActions = tab.indexOf('data-naming-actions');
  const iCount = tab.indexOf('aria-label="候选数量"');
  const iShuffle = tab.indexOf('data-naming-shuffle');
  const iLocked = tab.indexOf('data-naming-locked');
  ok(iActions > 0 && iCount > iActions && iShuffle > iCount && iLocked > iShuffle,
    '操作栏内顺序：数量组 → 换一批 → 已锁定 N');
  ok(/已锁定 \{lockedCount\}/.test(tab), '已锁定计数来自当前批次');
  ok(/data-naming-filters-panel/.test(tab), '筛选条');
  ok(tab.indexOf('data-naming-filters-panel') < tab.indexOf('data-naming-actions'), '操作栏在筛选条下面');
});

// ================= 5. 请求体 =================
test('W396-5：generate 请求体——只带有效筛选、空值不发、length 转整数、exclude 去重、seed 可选', () => {
  deepStrictEqual(buildNamingGenerateBody({
    kind: 'P', count: 10, validFilters: KIND_P.valid_filters,
    filters: { gender: '女', era: '古风', tone: ' 清冷 ', surname: '林', length: '3' },
  }), { kind: 'P', count: 10, gender: '女', era: '古风', tone: '清冷', surname: '林', length: 3 });

  // 无效筛选项即使 UI 残留值也不发（BEAST 只允许 tone/length）
  deepStrictEqual(buildNamingGenerateBody({
    kind: 'BEAST', count: 10, validFilters: KIND_BEAST.valid_filters,
    filters: { gender: '女', era: '古风', tone: '火', surname: '林', length: '3' },
  }), { kind: 'BEAST', count: 10, tone: '火', length: 3 });

  deepStrictEqual(buildNamingGenerateBody({
    kind: 'P', count: 10, validFilters: KIND_P.valid_filters,
    filters: { gender: '', era: '', tone: '   ', surname: '', length: '' },
  }), { kind: 'P', count: 10 }, '空值不发、不出现 exclude/seed');

  deepStrictEqual(buildNamingGenerateBody({
    kind: 'P', count: 5, validFilters: [], exclude: ['林晚', '林晚', ' ', '苏念'], seed: 7,
  }), { kind: 'P', count: 5, exclude: ['林晚', '苏念'], seed: 7 });

  strictEqual(buildNamingGenerateBody({ kind: 'P', count: 10, validFilters: ['length'], filters: { length: '1' } }).length, undefined, 'length<2 忽略');
  strictEqual(buildNamingGenerateBody({ kind: 'P', count: 10, validFilters: ['length'], filters: { length: '11' } }).length, undefined, 'length>10 忽略');
  strictEqual(buildNamingGenerateBody({ kind: 'P', count: 10, validFilters: ['length'], filters: { length: '2.5' } }).length, undefined, '非整数忽略');
  strictEqual(buildNamingGenerateBody({ kind: 'P', count: 10, validFilters: ['length'], filters: { length: '2' } }).length, 2);
  strictEqual(buildNamingGenerateBody({ kind: 'P', count: 10, validFilters: ['length'], filters: { length: '10' } }).length, 10);
  strictEqual(buildNamingGenerateBody({ kind: ' P ', count: 10 }).kind, 'P', 'kind 去空格');
});

// ================= 6. 换一个 / 换一批 / 锁定 =================
test('W396-6：「换一个」只换这一张：count=1 + exclude 当前批所有名（含锁定）；锁定项不可换', () => {
  const tab = read(TAB);
  ok(/count: 1,[\s\S]{0,180}exclude: candidates\.map\(x => x\.name\)/.test(tab), '换一个请求 count=1 且 exclude 当前批全部名字');
  ok(/if \(!kind \|\| genLoading \|\| replacing\) return;/.test(tab), '并发保护');
  ok(/if \(locked\.includes\(c\.name\)\) return;/.test(tab), '锁定项不参与替换');
  ok(/next\[idx\] = fresh;/.test(tab), '只替换该张卡（原位替换，其余不动）');
  ok(/data-naming-replace/.test(tab), '卡片行内有「换一个」');
  ok(/disabled=\{locked \|\| replacing \|\| disabled\}/.test(tab), '锁定/替换中/批次生成中禁用「换一个」');
  ok(/title=\{locked \? '已锁定，先解锁再换' : '只换这一个名字'\}/.test(tab), '锁定后说明原因');
});

test('W396-6：锁定项置顶、跨批不参与替换；换一批保留锁定并重生成其余槽位', () => {
  const locked = [{ name: '沈砚' }, { name: '苏晚' }];
  const fresh = [{ name: '苏晚' }, { name: '顾清' }, { name: '林舟' }, { name: '陆离' }];
  deepStrictEqual(mergeLockedCandidates(locked, fresh, 4).map(x => x.name), ['沈砚', '苏晚', '顾清', '林舟'],
    '锁定项在前、同名新候选被去重、总数不超过 count');
  deepStrictEqual(mergeLockedCandidates(locked, fresh, 2).map(x => x.name), ['沈砚', '苏晚'], 'count 上限');
  deepStrictEqual(mergeLockedCandidates([], fresh, 10).map(x => x.name), ['苏晚', '顾清', '林舟', '陆离'], '无锁定原样');
  deepStrictEqual(mergeLockedCandidates(locked, [], 2).map(x => x.name), ['沈砚', '苏晚'], '新候选为空时保留锁定');
  deepStrictEqual(mergeLockedCandidates([{ name: 'A' }], [{ name: 'A' }, { name: 'B' }], 5).map(x => x.name), ['A', 'B'], '锁定同名不会被新鲜项替换');

  const list = [{ name: 'A' }, { name: 'B' }, { name: 'C' }, { name: 'D' }];
  deepStrictEqual(sortLockedFirst(list, ['C', 'B']).map(x => x.name), ['B', 'C', 'A', 'D'], '锁定置顶且组内保持原顺序（稳定）');
  deepStrictEqual(list.map(x => x.name), ['A', 'B', 'C', 'D'], '不修改入参');
  deepStrictEqual(sortLockedFirst(list, []).map(x => x.name), ['A', 'B', 'C', 'D']);

  const tab = read(TAB);
  ok(/generateBatch\(\{ keepLocked: true \}\)/.test(tab), '换一批 keepLocked=true');
  ok(/const requestCount = Math\.max\(1, targetCount - \(opts\.keepLocked \? lockedList\.length : 0\)\)/.test(tab), '换一批只请求未锁定槽位数');
  ok(/const exclude = opts\.keepLocked \? candidates\.map\(c => c\.name\) : \[\]/.test(tab), '换一批 exclude 当前整批名字');
  ok(/mergeLockedCandidates\(lockedList, fresh, targetCount\)/.test(tab), '换一批合并锁定项');
  ok(/sortLockedFirst\(candidates, locked\)/.test(tab), '渲染时锁定项置顶');
  ok(/setLocked\(prev => \(prev\.includes\(name\) \? prev\.filter\(n => n !== name\) : \[\.\.\.prev, name\]\)\)/.test(tab), '锁定/解锁切换');
  ok(/\{locked \? '解锁' : '锁定'\}/.test(tab), '按钮在锁定后显示「解锁」');
  ok(/if \(opts\.keepLocked && lockedList\.length >= targetCount\)/.test(tab), '全部锁定时不再请求');
});

// ================= 7. 候选卡片 =================
test('W396-7：卡片结构——名字大号主信息 → 拼音(多音字标出) → 标签 → 出处(仅诗词) → 换一个/锁定', () => {
  const tab = read(TAB);
  const start = tab.indexOf('function NamingCard(');
  const end = tab.indexOf('function CardSkeleton(');
  ok(start > 0 && end > start, '找到 NamingCard 区块');
  const card = tab.slice(start, end);

  ok(/text-\[20px\] font-semibold/.test(card), '名字 20px 主信息');
  ok(/data-naming-copy/.test(card) && /onClick=\{onCopy\}/.test(card), '点击名字=复制');
  ok(/title="点击复制名字"/.test(card));
  ok(/copied \? \([\s\S]*?data-naming-copied[\s\S]*?NAMING_COPIED_TEXT/.test(card), '复制后显示「已复制」反馈');
  strictEqual(NAMING_COPIED_TEXT, '已复制');
  ok(/data-naming-pinyin/.test(card) && /\{c\.pinyin\}/.test(card), '拼音行');
  ok(/data-naming-polyphone/.test(card) && /c\.polyphone/.test(card) && /多音字/.test(card), '多音字标出');
  ok(/data-naming-tags/.test(card) && /namingCandidateTags\(c\)/.test(card), '标签');
  ok(/sourceLine && \(/.test(card) && /data-naming-source/.test(card), '出处仅有值时才渲染（没有不占位）');
  ok(/namingSourceLine\(c\)/.test(card));
  ok(/data-naming-ops/.test(card), '行内操作区');
  ok(/data-naming-replace/.test(card) && /data-naming-lock/.test(card), '行内操作「换一个 / 锁定」');
  const buttons = (card.match(/<button\b/g) || []).length;
  strictEqual(buttons, 3, '卡片只有 3 个按钮：名字（复制）+ 换一个 + 锁定；不再堆独立复制按钮');
  ok(!/<button[^>]*>[^<]*复制/.test(card), '没有单独的复制按钮');
});

test('W396-7：标签与出处纯函数（性别/年代/气质、诗词出处、非诗词不占位）', () => {
  deepStrictEqual(
    namingCandidateTags({ name: 'x', gender: 'female', era: 'ancient', tone: ['清冷', '隐忍'], tags: ['清冷', '古风'] }),
    ['女', '古风', '清冷', '隐忍'],
    '性别/年代/气质/tags 去重去空',
  );
  deepStrictEqual(namingCandidateTags({ name: 'x', tone: '正道', tags: [] }), ['正道'], 'tone 是字符串也兼容');
  deepStrictEqual(namingCandidateTags({ name: 'x' }), [], '无字段的空标签');
  deepStrictEqual(namingCandidateTags(CANDIDATE), ['男', '古风', '清冷', '隐忍']);
  strictEqual(namingGenderLabel('male'), '男');
  strictEqual(namingGenderLabel('female'), '女');
  strictEqual(namingGenderLabel('unknown'), '');
  strictEqual(namingGenderLabel('other'), 'other', '未知值原样显示');
  strictEqual(namingEraLabel('modern'), '现代');
  strictEqual(namingEraLabel('ancient'), '古风');
  strictEqual(namingEraLabel('xianxia'), '仙侠');
  strictEqual(namingEraLabel(''), '');
  strictEqual(namingGenderLabel('male') !== namingGenderLabel('female'), true, '男/女标签不得相同');

  strictEqual(namingSourceLine({ name: 'x', source: { bank: '唐诗', license: 'MIT' } }), '出处：唐诗（MIT）');
  strictEqual(
    namingSourceLine({ name: 'x', source: { bank: 'chinese-poetry', book: '山行', line: '远上寒山石径斜', license: 'MIT' } }),
    '出处：chinese-poetry · 山行 · 「远上寒山石径斜」（MIT）',
  );
  strictEqual(namingSourceLine({ name: 'x', source: { bank: 'self-built', license: 'internal' } }), '', '非诗词来源不占位');
  strictEqual(namingSourceLine({ name: 'x', source: { bank: '词根表' } }), '', '非诗词来源不占位');
  strictEqual(namingSourceLine({ name: 'x', source: null }), '');
  strictEqual(namingSourceLine({ name: 'x' }), '');
});

// ================= 7b. W395：中英文候选标签 =================
test('W395-2：候选卡标签同时认中文规范值与英文别名（中文原样、英文映射）', () => {
  // 中文规范值（W393 实际下发）：原样显示
  strictEqual(namingGenderLabel('男'), '男');
  strictEqual(namingGenderLabel('女'), '女');
  strictEqual(namingGenderLabel('中性'), '中性');
  strictEqual(namingEraLabel('古风'), '古风');
  strictEqual(namingEraLabel('现代'), '现代');
  strictEqual(namingEraLabel('民国'), '民国');
  // 中文非规范别名按「中文原样」处理
  strictEqual(namingEraLabel('古代'), '古代');
  strictEqual(namingEraLabel('仙侠'), '仙侠');
  strictEqual(namingGenderLabel('其他'), '其他');
  // 英文别名映射（旧后端/旧数据）
  strictEqual(namingGenderLabel('male'), '男');
  strictEqual(namingGenderLabel('female'), '女');
  strictEqual(namingGenderLabel('unknown'), '');
  strictEqual(namingEraLabel('modern'), '现代');
  strictEqual(namingEraLabel('ancient'), '古风');
  strictEqual(namingEraLabel('xianxia'), '仙侠');
  // 同一含义的中英文写法必须落成同一个标签（用户会在同屏比对）
  strictEqual(namingGenderLabel('male'), namingGenderLabel('男'));
  strictEqual(namingGenderLabel('female'), namingGenderLabel('女'));
  strictEqual(namingGenderLabel('unknown'), namingGenderLabel(''));
  strictEqual(namingEraLabel('ancient'), namingEraLabel('古风'));
  strictEqual(namingEraLabel('modern'), namingEraLabel('现代'));
  strictEqual(namingEraLabel('xianxia'), namingEraLabel('仙侠'));
  strictEqual(namingEraLabel(''), '');
  // 卡片标签实际组合：中文/英文各一组必须得到同样结果
  deepStrictEqual(
    namingCandidateTags({ name: 'x', gender: '女', era: '古风', tone: ['清冷'], tags: ['古风'] }),
    namingCandidateTags({ name: 'x', gender: 'female', era: 'ancient', tone: ['清冷'], tags: ['古风'] }),
    '中文组与英文组标签必须逐字相同',
  );
  // W393 真实候选：tags 里是内部备注，不能当用户标签渲染
  deepStrictEqual(
    namingCandidateTags({ name: '沈冰湘', gender: '女', era: '古风', tone: ['清冷'], tags: ['polyphone'] }),
    ['女', '古风', '清冷'],
    'polyphone 不进标签（多音字另有独立小标）',
  );
  deepStrictEqual(
    namingCandidateTags({ name: 'x', tags: ['polyphone', 'used_name_avoided', '古风'] }),
    ['古风'],
    'used_name_avoided 不进标签；普通 tag 保留',
  );
  deepStrictEqual(namingCandidateTags({ name: 'x', tags: ['POLYPHONE'] }), [], '大小写容错');
  // W400 真实候选：tags 还带 era:/tone: 命名空间内部标签，字段已有性别/年代/气质，不重复当用户标签
  deepStrictEqual(
    namingCandidateTags({ name: '陈月娟', gender: '女', era: '古风', tone: ['清冷', '温润'], tags: ['era:古风', 'era:现代', 'tone:清冷'] }),
    ['女', '古风', '清冷', '温润'],
    'era:/tone: 内部标签不渲染',
  );
  ok(/NAMING_INTERNAL_TAG_RE/.test(read(LIB)), 'lib 导出过滤正则');
  ok(/internal\.has\(s\.toLowerCase\(\)\) \|\| NAMING_INTERNAL_TAG_RE\.test\(s\)/.test(read(LIB)), '过滤条件生效');
});

// ================= 8. 试运行标 =================
test('W396-8：quality_tier==="trial" 的类目标「试运行」；core/缺失不标', () => {
  strictEqual(namingTrial('trial'), true);
  strictEqual(namingTrial(' TRIAL '), true);
  strictEqual(namingTrial('core'), false);
  strictEqual(namingTrial(''), false);
  strictEqual(namingTrial(undefined), false);
  strictEqual(namingTrial('unknown'), false);
  strictEqual(NAMING_TRIAL_TEXT, '试运行');
  const tab = read(TAB);
  ok(/namingTrial\(k\.quality_tier\)/.test(tab), '类目 chip 按 kind.quality_tier 判断');
  ok(/data-naming-trial/.test(tab) && /\{NAMING_TRIAL_TEXT\}/.test(tab), '试运行小标');
  ok(/namingTrial\(activeKind\?\.quality_tier\) \|\| namingTrial\(meta\.quality_tier\)/.test(tab), '当前类目摘要也标试运行（含响应档位兜底）');
});

// ================= 8b. W395：available_count 上限不显示假精确 =================
test('W395-3：available_count >= 20000 显示「候选充足」，其余显示「可用 N 个」', () => {
  strictEqual(NAMING_AVAILABLE_CAP, 20000);
  strictEqual(NAMING_AVAILABLE_CAP_TEXT, '候选充足');
  strictEqual(namingAvailabilityText(20000), '候选充足', '上限 20000 不写「可用 20000 个」');
  strictEqual(namingAvailabilityText(25000), '候选充足');
  strictEqual(namingAvailabilityText(19999), '可用 19999 个');
  strictEqual(namingAvailabilityText(820), '可用 820 个');
  strictEqual(namingAvailabilityText(0), '可用 0 个');
  strictEqual(namingAvailabilityText(undefined), '');
  strictEqual(namingAvailabilityText(null), '');
  strictEqual(namingAvailabilityText('20000'), '', '非数字不硬算');
  strictEqual(namingAvailabilityText(NaN), '');
  const tab = read(TAB);
  const libSrc = read(LIB);
  ok(/export const NAMING_AVAILABLE_CAP = 20000/.test(libSrc));
  ok(/export const NAMING_AVAILABLE_CAP_TEXT = '候选充足'/.test(libSrc));
  ok(/function namingAvailabilityText/.test(libSrc));
  ok(/const availabilityText = namingAvailabilityText\(activeKind\?\.available_count\)/.test(tab), '组件用统一函数生成文案');
  ok(/availabilityText && <span className="tabular-nums">· \{availabilityText\}<\/span>/.test(tab), '摘要行渲染统一文案');
  ok(!/可用 \{available\} 个/.test(tab), '不再直接渲染「可用 20000 个」');
  ok(!/可用 20000 个/.test(libSrc) && !/可用 20000 个/.test(tab), '页面不出现「可用 20000 个」');
  ok(!/meta\.naming_version/.test(tab), '不把 64 位 naming_version hash 直接铺在摘要行');
});

// ================= 8c. W397：length_range 驱动字数输入 =================
test('W397-1：length_range 设置 placeholder/min/max 并前端校验；缺失/非法回退 2–10', () => {
  deepStrictEqual(NAMING_DEFAULT_LENGTH_RANGE, [2, 10]);
  deepStrictEqual(namingLengthRange(KIND_P), [2, 3]);
  deepStrictEqual(namingLengthRange(KIND_SECT), [2, 4]);
  deepStrictEqual(namingLengthRange(KIND_BEAST), [3, 4]);
  deepStrictEqual(namingLengthRange(KIND_WORK), [4, 4], '书名固定 4 字');
  deepStrictEqual(namingLengthRange(KIND_OLD), [2, 10], '无 length_range 回退现范围');
  deepStrictEqual(namingLengthRange(null), [2, 10]);
  deepStrictEqual(namingLengthRange({ length_range: [5, 3] }), [2, 10], 'min>max 非法回退');
  deepStrictEqual(namingLengthRange({ length_range: [2] }), [2, 10], '长度不对回退');
  deepStrictEqual(namingLengthRange({ length_range: ['2', '3'] }), [2, 3], '数字字符串也认');
  deepStrictEqual(namingLengthRange({ length_range: [2.5, 4] }), [2, 10], '非整数回退');
  strictEqual(namingLengthRuleText([2, 3]), '字数需为 2–3 的整数');
  strictEqual(namingLengthRuleText([4, 4]), '字数只能是 4 字');
  strictEqual(namingLengthInvalid('', [4, 4]), false, '留空=不限');
  strictEqual(namingLengthInvalid('   ', [4, 4]), false);
  strictEqual(namingLengthInvalid('4', [4, 4]), false);
  strictEqual(namingLengthInvalid('3', [4, 4]), true);
  strictEqual(namingLengthInvalid('5', [4, 4]), true);
  strictEqual(namingLengthInvalid('2', [2, 3]), false);
  strictEqual(namingLengthInvalid('3', [2, 3]), false);
  strictEqual(namingLengthInvalid('4', [2, 3]), true);
  strictEqual(namingLengthInvalid('2.5', [2, 10]), true);
  strictEqual(namingLengthInvalid('abc', [2, 10]), true);
  // 源码：输入框 min/max/placeholder 与提交校验都读 length_range
  const tab = read(TAB);
  const libSrc = read(LIB);
  ok(/length_range\?: unknown/.test(libSrc), 'NamingKind 类型含 length_range');
  ok(/export const NAMING_DEFAULT_LENGTH_RANGE: \[number, number\] = \[2, 10\]/.test(libSrc));
  ok(/export function namingLengthRange/.test(libSrc));
  ok(/const lengthRange = namingLengthRange\(activeKind\);/.test(tab), '当前 kind 的字数范围');
  ok(/min=\{key === 'length' \? lengthRange\[0\] : undefined\}/.test(tab), 'min 取 length_range[0]');
  ok(/max=\{key === 'length' \? lengthRange\[1\] : undefined\}/.test(tab), 'max 取 length_range[1]');
  ok(/const placeholder = key === 'tone' \? '如：清冷' : key === 'surname' \? '如：林' : lengthRangeText;/.test(tab), 'placeholder 显示范围（如 2–3 / 4）');
  ok(/const range = namingLengthRange\(activeKind\);/.test(tab), '提交校验读当前 kind 范围');
  ok(/if \(namingLengthInvalid\(raw, range\)\)/.test(tab), '前端校验');
  ok(/push\('info', namingLengthRuleText\(range\), '留空表示不限'\)/.test(tab), '超范围提示当前 kind 范围');
  ok(!/字数需为 2–10 的整数/.test(tab), '组件里不再写死 2–10 提示');
});

// ================= 9. 空 / 加载 / 错误态 =================
test('W396-9：后端未部署 →「起名服务未就绪」，不崩不空白；空/加载/错误态齐全', () => {
  strictEqual(NAMING_UNREADY_TITLE, '起名服务未就绪');
  ok(NAMING_UNREADY_DESC.includes('部署后刷新'));
  strictEqual(isNamingUnavailable({ status: 404, message: 'HTTP 404: Not Found' }), true);
  strictEqual(isNamingUnavailable({ status: 405 }), true);
  strictEqual(isNamingUnavailable({ status: 501 }), true);
  strictEqual(isNamingUnavailable(Object.assign(new Error('HTTP 404: Not Found'), { status: 404 })), true);
  strictEqual(isNamingUnavailable({ status: 422, message: 'HTTP 422: 参数错误' }), false, '参数错误不是未就绪');
  strictEqual(isNamingUnavailable({ status: 500, message: 'HTTP 500: boom' }), false);
  strictEqual(isNamingUnavailable(null), false);

  const libSrc = read(LIB);
  ok(/export const NAMING_UNREADY_TITLE = '起名服务未就绪'/.test(libSrc));
  const tab = read(TAB);
  ok(/setKindsError\(failureViewOf\(e, '起名服务加载失败'\)\)/.test(tab), 'kinds 加载失败有错误态');
  ok(/setGenError\(failureViewOf\(e, '起名失败'\)\)/.test(tab), 'generate 失败有错误态');
  ok(/const info = failureViewOf\(e, '换一个失败'\)/.test(tab), '换一个失败有处理');
  ok(/if \(info\.unready\) setGenError\(info\);/.test(tab), '未就绪升级为错误态');
  ok(/data-naming-unready=\{view\.unready \? 'true' : 'false'\}/.test(tab), '未就绪标记');
  ok(/data-naming-loading/.test(tab), '加载态');
  ok(/CardSkeleton/.test(tab), '骨架屏');
  ok(/data-naming-empty/.test(tab), '空态');
  ok(/data-naming-error/.test(tab), '错误态');
  ok(/data-naming-retry/.test(tab) && /onRetry/.test(tab), '错误态可重试');
  ok(/暂无可用的起名类型/.test(tab), 'kinds 返回空列表时有空态');
});

test('W396-9：脏响应不崩——候选列表过滤非对象/缺 name；空 candidates 正常返回空数组', () => {
  deepStrictEqual(namingCandidatesOf(null), []);
  deepStrictEqual(namingCandidatesOf({}), []);
  deepStrictEqual(namingCandidatesOf({ candidates: 'x' }), []);
  deepStrictEqual(namingCandidatesOf({ candidates: [null, 3, {}, { name: '  ' }, { name: ' 林舟 ', pinyin: 'lín zhōu' }] }),
    [{ name: '林舟', pinyin: 'lín zhōu' }]);
  const tab = read(TAB);
  ok(/namingCandidatesOf\(resp\)/.test(tab), 'generate 响应用 namingCandidatesOf 归一');
  ok(/const items = Array\.isArray\(d\?\.items\)/.test(tab), 'kinds 响应判空');
});

// ================= 10. 移动端两列、不横向溢出 =================
test('W396-10：移动端两列卡、桌面栅格；长名字换行不断行溢出', () => {
  const tab = read(TAB);
  ok(/grid grid-cols-2 gap-2\.5 sm:grid-cols-3 lg:grid-cols-4 xl:grid-cols-5/.test(tab), '移动端两列；桌面 3/4/5 列');
  ok(/min-w-0/.test(tab), '卡片与容器允许收缩');
  ok(/break-all text-\[20px\]/.test(tab), '名字可断行，不撑破卡片');
  ok(/break-words/.test(tab), '拼音可断行');
  ok(/flex-wrap/.test(tab), '标签/按钮行可换行');
  ok(/min-w-0 flex-1/.test(tab), '名字列可收缩');
});

// ================= 11. lib 导出与镜像防漂移 =================
test('W396-11：lib/naming.ts 导出与镜像一一对应（防镜像偏离）', () => {
  const libSrc = read(LIB);
  for (const fn of [
    'namingGenderLabel', 'namingEraLabel', 'namingTrial', 'namingFilterChoices', 'namingFilterOptions', 'namingFilterKeys',
    'buildNamingGenerateBody', 'namingCandidatesOf', 'namingCandidateTags', 'namingSourceLine',
    'sortLockedFirst', 'mergeLockedCandidates', 'isNamingUnavailable', 'namingAvailabilityText',
    'namingLengthRange', 'namingLengthRuleText', 'namingLengthInvalid',
  ]) {
    ok(libSrc.includes(`export function ${fn}`), `lib 导出 ${fn}`);
  }
  for (const c of [
    'NAMING_FILTER_ORDER', 'NAMING_FILTER_LABEL', 'NAMING_COUNT_OPTIONS', 'NAMING_TRIAL_TEXT',
    'NAMING_COPIED_TEXT', 'NAMING_UNREADY_TITLE', 'NAMING_UNREADY_DESC', 'NAMING_KIND_LABEL_FALLBACK',
    'NAMING_AVAILABLE_CAP', 'NAMING_AVAILABLE_CAP_TEXT', 'NAMING_INTERNAL_TAGS', 'NAMING_INTERNAL_TAG_RE',
    'NAMING_DEFAULT_LENGTH_RANGE',
  ]) {
    ok(libSrc.includes(`export const ${c}`), `lib 导出 ${c}`);
  }
  ok(/export async function copyToClipboard/.test(libSrc));
  ok(/navigator\.clipboard\?\.writeText/.test(libSrc) && /execCommand\('copy'\)/.test(libSrc), '复制有回退');
});
