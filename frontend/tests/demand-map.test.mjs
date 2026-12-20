/**
 * W303 需求地图（候选空槽）· 纯逻辑回归。
 * 纯 node：`node --test tests/demand-map.test.mjs`
 * 逻辑与 frontend/src/lib/demandMap.ts 同源（内联镜像 + 源码层断言，防镜像偏离）。
 */
import { deepStrictEqual, ok, strictEqual } from 'node:assert';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

const LIB = new URL('../src/lib/demandMap.ts', import.meta.url);
const PAGE = new URL('../src/components/DemandMapPage.tsx', import.meta.url);
const API = new URL('../src/lib/api.ts', import.meta.url);
const read = u => readFileSync(u, 'utf8');

// ---------- 镜像：口径文案 ----------
const DEMAND_DISCLAIMER = '只统计榜单可见条目，不代表全站供给；空槽是候选，不是真空。';
const DATA_UNAVAILABLE_TEXT = '数据不足';
const NOT_AVAILABLE_DASH = '—';
const APPROX_BADGE_TEXT = '近似';
const SAMPLE_ACCUMULATING_TEXT = '样本积累中，当前仅能做分布观察';
const ENTRIES_LIMIT = 20;
const ENTRIES_MISSING_TEXT = '接口未提供条目明细，当前只能看到汇总';
const ENTRIES_EMPTY_TEXT = '该格子没有可列出的条目';
const UNAVAILABLE_KEY_ALIAS = { gap: 'supply_gap', supply_total_capped: 'supply_total' };
const UNAVAILABLE_FALLBACK = [
  { key: 'supply_total', label: '在架总量', reason: '平台只给榜单，无全站总量' },
  { key: 'supply_gap', label: '供给缺口', reason: '没有分母，无法计算缺口' },
  { key: 'vacancy_days', label: '空置时长', reason: '无历史在架快照，无法计算空置时长' },
  { key: 'revenue_share', label: '平台分账', reason: '平台不公开，本图不含收益推算' },
];
const LEGEND_FALLBACK = {
  turnover_top_n: '分母是榜位不是作品总量；统一取前 20 名，非全榜。',
  new_faces: '只统计新上架 ID；题材抓取失败计入未归类。',
};
const FORM_ORDER = ['manju', 'short_drama', 'novel'];
const FORM_ALIAS = { live_short: 'short_drama', duanju: 'short_drama', manhua: 'manju' };
const canonicalForm = form => FORM_ALIAS[String(form ?? '').trim()] || String(form ?? '').trim();
const SOURCE_LABEL = {
  iqiyi_anime: '爱奇艺漫剧榜', iqiyi_short: '爱奇艺短剧榜', hongguo_hot_ai: '红果（AI 热度榜）',
  qidian_yuepiao: '起点月票榜', qidian_newbook: '起点新书榜',
  hongguo: '红果', qidian: '起点中文网', fanqie: '番茄小说', baidu_hot: '百度热搜', yangguang: '央广',
};
const SOURCE_PREFIX_LABEL = [['qidian_category', '起点分类榜']];
function sourceLabel(source) {
  const key = String(source ?? '').trim();
  if (!key) return '';
  const hit = SOURCE_LABEL[key];
  if (hit) return hit;
  for (const [prefix, label] of SOURCE_PREFIX_LABEL) {
    if (key === prefix || key.startsWith(`${prefix}:`)) return label;
  }
  return key;
}
function sourceLabels(list) {
  return (Array.isArray(list) ? list : []).map(sourceLabel).filter(Boolean);
}
const HEAT_METRIC_ORDER = ['turnover_top_n', 'new_faces'];

// ---------- 镜像：纯函数 ----------
function finiteOrNull(v) {
  const n = Number(v);
  return v == null || v === '' || !Number.isFinite(n) ? null : n;
}
function heatMetricOf(cell) {
  const m = cell?.metrics;
  if (!m) return null;
  for (const key of HEAT_METRIC_ORDER) {
    const v = finiteOrNull(m[key]);
    if (v != null) return { key, value: v };
  }
  return null;
}
const cellState = cell => (heatMetricOf(cell) ? 'data' : 'insufficient');
function heatLevelOf(metric) {
  if (!metric) return 0;
  const v = metric.value;
  if (metric.key === 'turnover_top_n') {
    const pct = v <= 1 ? v * 100 : v;
    if (pct <= 0) return 1;
    if (pct < 10) return 1;
    if (pct < 25) return 2;
    if (pct < 45) return 3;
    return 4;
  }
  if (v <= 0) return 1;
  if (v < 3) return 1;
  if (v < 8) return 2;
  if (v < 20) return 3;
  return 4;
}
function metricText(key, value) {
  const v = finiteOrNull(value);
  if (v == null) return DATA_UNAVAILABLE_TEXT;
  if (key === 'turnover_top_n') return `${(v <= 1 ? v * 100 : v).toFixed(1)}%`;
  return `${Math.round(v)} 条`;
}
function numberText(value, unit = '') {
  const v = finiteOrNull(value);
  if (v == null) return DATA_UNAVAILABLE_TEXT;
  const s = Number.isInteger(v) ? String(v) : v.toLocaleString('zh-CN', { maximumFractionDigits: 1 });
  return unit ? `${s} ${unit}` : s;
}
const isApprox = cell => cell?.quality?.approx === true;
function legendOf(key, legend) {
  const fromApi = legend?.[key];
  if (typeof fromApi === 'string' && fromApi.trim()) return fromApi.trim();
  return LEGEND_FALLBACK[key];
}
function sufficiencyView(s) {
  const days = finiteOrNull(s?.days_available);
  const need = finiteOrNull(s?.days_required_for_turnover);
  const readyFlag = s?.ready === true;
  const ready = readyFlag && days != null && need != null && days >= need;
  const parts = [];
  parts.push(days == null ? `数据天数：${DATA_UNAVAILABLE_TEXT}` : `已积累 ${days} 天数据`);
  parts.push(need == null ? `换手率需要天数：${DATA_UNAVAILABLE_TEXT}` : `换手率需要 ${need} 天`);
  return { pending: !ready, text: parts.join(' · '), hint: ready ? '' : SAMPLE_ACCUMULATING_TEXT };
}
function orderedForms(forms) {
  const list = Array.isArray(forms) ? forms.filter(f => f && typeof f.form === 'string') : [];
  const rank = f => { const i = FORM_ORDER.indexOf(canonicalForm(f.form)); return i < 0 ? FORM_ORDER.length : i; };
  return list.slice().sort((a, b) => rank(a) - rank(b));
}
function groupByL1(form) {
  const cells = Array.isArray(form?.cells) ? form.cells : [];
  const out = [];
  const idx = new Map();
  for (const c of cells) {
    const l1 = String(c?.genre_l1 ?? '未归类');
    if (!idx.has(l1)) { idx.set(l1, out.length); out.push({ l1, cells: [] }); }
    out[idx.get(l1)].cells.push(c);
  }
  return out;
}
function formStats(form) {
  const cells = Array.isArray(form?.cells) ? form.cells : [];
  return { total: cells.length, insufficient: cells.filter(c => cellState(c) === 'insufficient').length };
}
function cellIdOf(form, cell) { return `${form}::${cell.genre_l1}::${cell.genre_l2}`; }
function unavailableItems(list) {
  const raw = Array.isArray(list) ? list.filter(u => u && typeof u.key === 'string') : [];
  const given = [];
  const seen = new Set();
  for (const u of raw) {
    const key = UNAVAILABLE_KEY_ALIAS[u.key] || u.key;
    if (seen.has(key)) continue;
    seen.add(key);
    given.push({ ...u, key });
  }
  const byKey = new Map(given.map(u => [u.key, u]));
  const out = UNAVAILABLE_FALLBACK.map(f => {
    const hit = byKey.get(f.key);
    if (!hit) return f;
    return { key: f.key, label: String(hit.label || f.label), reason: String(hit.reason || f.reason) };
  });
  const known = new Set(UNAVAILABLE_FALLBACK.map(f => f.key));
  for (const u of given) {
    if (!known.has(u.key)) out.push({ key: u.key, label: String(u.label || u.key), reason: String(u.reason || '') });
  }
  return out;
}
function cellItemRows(cell) {
  if (Array.isArray(cell?.items)) return cell.items;
  if (Array.isArray(cell?.entries)) return cell.entries;
  return null;
}
function cellItemsSource(cell) {
  if (Array.isArray(cell?.items)) return 'items';
  if (Array.isArray(cell?.entries)) return 'entries';
  return 'none';
}
function itemHeatText(value) {
  const v = finiteOrNull(value);
  if (v == null) return NOT_AVAILABLE_DASH;
  return Number.isInteger(v) ? String(v) : v.toLocaleString('zh-CN', { maximumFractionDigits: 1 });
}
function cellEvidence(form, cell) {
  const raw = cellItemRows(cell);
  const itemsSource = cellItemsSource(cell);
  const shown = raw ? raw.slice(0, ENTRIES_LIMIT) : [];
  const byDayRaw = cell?.turnover_by_day;
  const turnoverByDay = Array.isArray(byDayRaw)
    ? byDayRaw.filter(x => x && typeof x.date === 'string' && Number.isFinite(Number(x.value))).slice(0, 31)
      .map(x => ({ date: String(x.date), value: Number(x.value) }))
    : [];
  return {
    form: form.form, formLabel: form.label || form.form,
    sources: Array.isArray(form.sources) ? form.sources.filter(Boolean) : [],
    cell, items: raw, itemsShown: shown,
    itemsTruncated: !!raw && raw.length > ENTRIES_LIMIT, itemsSource, turnoverByDay,
  };
}
function windowText(w) {
  const from = String(w?.from || '').trim();
  const to = String(w?.to || '').trim();
  if (from && to) return `${from} ~ ${to}`;
  if (to) return `截至 ${to}`;
  const days = finiteOrNull(w?.days);
  return days == null ? DATA_UNAVAILABLE_TEXT : `近 ${days} 天`;
}
function isApiReady(resp) {
  if (!resp || typeof resp !== 'object') return false;
  return Array.isArray(resp.forms) && resp.forms.length > 0;
}

// ---------- 样例数据（形状照契约） ----------
const cell = over => ({
  genre_l1: '悬疑灵异', genre_l2: '规则怪谈',
  metrics: { top_n: 20, turnover_top_n: null, new_faces: null, heat_median: 1234, rank_churn: null, samples: 89, days: 1 },
  quality: { approx: true, note: '仅 1 天样本，换手率不可算' },
  ...over,
});
const RESP_1DAY = {
  generated_at: '2026-12-17 06:10:00',
  window: { days: 7, from: '2026-12-11', to: '2026-12-17' },
  sufficiency: { days_available: 1, days_required_for_turnover: 2, ready: false },
  forms: [{
    form: 'manju', label: '漫剧', sources: ['iqiyi_anime'],
    cells: [cell(), cell({ genre_l1: '都市', genre_l2: '都市异能', metrics: { ...cell().metrics, turnover_top_n: 0.35, samples: 41 } })],
  }],
  unavailable: [
    { key: 'supply_total', label: '在架总量', reason: '平台只给榜单' },
    { key: 'supply_gap', label: '供给缺口', reason: '无分母' },
    { key: 'vacancy_days', label: '空置时长', reason: '无历史快照' },
    { key: 'revenue_share', label: '平台分账', reason: '平台不公开' },
  ],
  legend: { turnover_top_n: '分母是榜位不是作品总量；统一取前 20 名，非全榜。', new_faces: '只统计新上架 ID；题材抓取失败计入未归类。' },
};

// ================= 1. null 不许变成 0 =================
test('R1：null / 缺失 / 非法值一律显示「数据不足」，绝不回落成 0', () => {
  for (const v of [null, undefined, '', 'abc', NaN, Infinity]) {
    strictEqual(metricText('turnover_top_n', v), DATA_UNAVAILABLE_TEXT, String(v));
    strictEqual(metricText('new_faces', v), DATA_UNAVAILABLE_TEXT, String(v));
    strictEqual(numberText(v, '条'), DATA_UNAVAILABLE_TEXT, String(v));
  }
  // 真的 0 要显示 0 ——「没采到」和「真的没有」是两件事
  strictEqual(metricText('turnover_top_n', 0), '0.0%');
  strictEqual(metricText('new_faces', 0), '0 条');
  strictEqual(numberText(0, '条'), '0 条');
  // 源码层：页面不得用 `|| 0` / `?? 0` 给指标兜底
  const src = read(PAGE);
  ok(!/turnover_top_n[^\n]*(\|\|\s*0|\?\?\s*0)/.test(src), 'turnover_top_n 不得用 0 兜底');
  ok(!/new_faces[^\n]*(\|\|\s*0|\?\?\s*0)/.test(src), 'new_faces 不得用 0 兜底');
});

test('R1：格子颜色优先 turnover_top_n，其次 new_faces；都没有 → 数据不足（斜纹）', () => {
  strictEqual(heatMetricOf(cell()), null, '两个都为 null 时没有上色指标');
  strictEqual(cellState(cell()), 'insufficient');
  const both = cell({ metrics: { ...cell().metrics, turnover_top_n: 0.2, new_faces: 9 } });
  deepStrictEqual(heatMetricOf(both), { key: 'turnover_top_n', value: 0.2 });
  const onlyNew = cell({ metrics: { ...cell().metrics, new_faces: 9 } });
  deepStrictEqual(heatMetricOf(onlyNew), { key: 'new_faces', value: 9 });
  strictEqual(cellState(onlyNew), 'data');
  // 0 是有效值（真的 0），仍然上色，不是「数据不足」
  strictEqual(cellState(cell({ metrics: { ...cell().metrics, turnover_top_n: 0 } })), 'data');
  // 档位
  strictEqual(heatLevelOf(null), 0);
  strictEqual(heatLevelOf({ key: 'turnover_top_n', value: 0.05 }), 1);
  strictEqual(heatLevelOf({ key: 'turnover_top_n', value: 0.20 }), 2);
  strictEqual(heatLevelOf({ key: 'turnover_top_n', value: 0.35 }), 3);
  strictEqual(heatLevelOf({ key: 'turnover_top_n', value: 0.60 }), 4);
  strictEqual(heatLevelOf({ key: 'turnover_top_n', value: 35 }), 3, '35 当作 35%');
  // 源码层：两种指标是唯一的上色依据
  const lib = read(LIB);
  ok(/export const HEAT_METRIC_ORDER = \['turnover_top_n', 'new_faces'\] as const;/.test(lib), '上色指标只这两个');
});

// ================= 2. 三张图分开，不合并 =================
test('R2：三种形式各自成图，不提供合并视图 / 不跨形式加总', () => {
  // 后端 demand_map.py 真实 key：manju / short_drama / novel
  const forms = [
    { form: 'novel', label: '小说', cells: [] },
    { form: 'short_drama', label: '短剧', cells: [] },
    { form: 'manju', label: '漫剧', cells: [] },
  ];
  deepStrictEqual(orderedForms(forms).map(f => f.form), ['manju', 'short_drama', 'novel']);
  // 别名 live_short 不能被排到最后
  strictEqual(canonicalForm('live_short'), 'short_drama');
  deepStrictEqual(orderedForms([{ form: 'novel' }, { form: 'live_short' }, { form: 'manju' }]).map(f => f.form),
    ['manju', 'live_short', 'novel'], '短剧别名也必须排在小说前面');
  // 未知形式保留（不丢数据），但排最后且不与已知形式合并
  const mixed = orderedForms([{ form: 'unknown_x', label: 'X' }, ...forms]);
  strictEqual(mixed.length, 4);
  strictEqual(mixed[3].form, 'unknown_x');
  // 空输入安全
  deepStrictEqual(orderedForms(null), []);
  deepStrictEqual(orderedForms(undefined), []);
  const src = read(PAGE).replace(/\{\/\*[\s\S]*?\*\/\}/g, '');   // 注释不算实现
  ok(!/forms\.reduce|forms\.flatMap|合并视图|全部形式/.test(src), '页面不得把三种形式合并');
  ok(/forms\.map\(f => \(/.test(src), '每种形式渲染一张图');
  ok(/不与其它形式加总/.test(src), '图上要写形式不可加总');
});

// ================= 3. 不可得四项永远显性 =================
test('R3：「不可得」四项始终齐全，显示「—」+ 原因，不许用 0 或估算', () => {
  const full = unavailableItems(RESP_1DAY.unavailable);
  deepStrictEqual(full.map(u => u.label), ['在架总量', '供给缺口', '空置时长', '平台分账']);
  for (const u of full) ok(u.reason.length > 0, `${u.label} 必须有原因`);
  // 契约什么都没给（例如接口未就绪）→ 仍然四项齐全，用兜底原因
  const fallback = unavailableItems(null);
  strictEqual(fallback.length, 4);
  deepStrictEqual(fallback.map(u => u.key), ['supply_total', 'supply_gap', 'vacancy_days', 'revenue_share']);
  // 后端新增的不可得项也显示
  const extra = unavailableItems([...RESP_1DAY.unavailable, { key: 'episode_count', label: '短剧集数', reason: '无可信来源' }]);
  strictEqual(extra.length, 5);
  strictEqual(extra[4].label, '短剧集数');
  // 契约给了新原因 → 用契约的，不用兜底的
  strictEqual(unavailableItems([{ key: 'supply_total', label: '在架总量', reason: '新原因' }])[0].reason, '新原因');
  // 页面：任何状态都渲染「不可得」区，且用「—」
  const src = read(PAGE);
  ok(/<UnavailablePanel items=\{unavailable\} \/>/.test(src), '不可得区必须在所有状态之后渲染');
  ok(/NOT_AVAILABLE_DASH/.test(src), '不可得区显示「—」');
  ok(!/不可得[^\n]*\b0\b(?!\s*项)/.test(src), '不可得区不得出现 0');
  strictEqual(NOT_AVAILABLE_DASH, '—');
});

// ================= 4. 近似标记 + tooltip 取 legend =================
test('R4：近似指标带「近似」小标，tooltip 内容取契约 legend；缺 legend 走口径文档兜底', () => {
  strictEqual(APPROX_BADGE_TEXT, '近似');
  strictEqual(isApprox(cell()), true);
  for (const v of [false, undefined, null, 'true', 1]) strictEqual(isApprox({ quality: { approx: v } }), false, String(v));
  // legend 优先契约
  strictEqual(legendOf('turnover_top_n', RESP_1DAY.legend), RESP_1DAY.legend.turnover_top_n);
  strictEqual(legendOf('new_faces', RESP_1DAY.legend), RESP_1DAY.legend.new_faces);
  // 契约没给 → 口径文档 §8 原文
  strictEqual(legendOf('turnover_top_n', {}), LEGEND_FALLBACK.turnover_top_n);
  strictEqual(legendOf('new_faces', null), LEGEND_FALLBACK.new_faces);
  // 空白字符串不算给了
  strictEqual(legendOf('turnover_top_n', { turnover_top_n: '   ' }), LEGEND_FALLBACK.turnover_top_n);
  const src = read(PAGE);
  ok(/function ApproxBadge/.test(src) && /role="tooltip"/.test(src), '近似小标要带 tooltip');
  ok(/<ApproxBadge text=\{legend\}/.test(src), 'tooltip 内容必须来自 legend');
  // 格子里的近似 tooltip 必须拿契约 legend（曾经传空对象 → 永远显示兜底口径）
  ok(!/legendOf\(metric\.key, \{\}\)/.test(src), '格子不得用空对象查 legend（会永远落兜底）');
  ok(/legendOf\(metric\.key, legendProp\)/.test(src), '格子要用传入的契约 legend');
  ok(/legend=\{legend\} selected=\{id === selectedId\}/.test(src), 'FormHeatmap 要把 legend 传给每个格子');
  ok(/<Tip text=\{legend\.turnover_top_n\}/.test(src) && /<Tip text=\{legend\.new_faces\}/.test(src), '图例里的口径也是 legend');
  // 悬停 / 键盘聚焦都能展开（触屏没有 hover）
  ok(/group-hover\/approx:block/.test(src) && /has-\[:focus-visible\]:block/.test(src), 'tooltip 悬停与键盘聚焦都能展开');
});

// ================= 5. 数据充分性 =================
test('R5：顶部显示 days_available / days_required_for_turnover，未就绪给温和提示', () => {
  const v = sufficiencyView(RESP_1DAY.sufficiency);
  strictEqual(v.pending, true);
  strictEqual(v.text, '已积累 1 天数据 · 换手率需要 2 天');
  strictEqual(v.hint, SAMPLE_ACCUMULATING_TEXT);
  // 就绪
  const r = sufficiencyView({ days_available: 3, days_required_for_turnover: 2, ready: true });
  strictEqual(r.pending, false);
  strictEqual(r.hint, '');
  // ready=true 但天数不够 → 仍然按未就绪（不信矛盾数据）
  strictEqual(sufficiencyView({ days_available: 1, days_required_for_turnover: 2, ready: true }).pending, true);
  // ready 缺失 → fail-closed
  strictEqual(sufficiencyView({ days_available: 5, days_required_for_turnover: 2 }).pending, true);
  strictEqual(sufficiencyView({ days_available: 5, days_required_for_turnover: 2 }).hint, SAMPLE_ACCUMULATING_TEXT);
  // 字段缺失
  const none = sufficiencyView(null);
  strictEqual(none.pending, true);
  ok(none.text.includes(DATA_UNAVAILABLE_TEXT), none.text);
  // ready 必须是严格 true
  strictEqual(sufficiencyView({ days_available: 5, days_required_for_turnover: 2, ready: 'true' }).pending, true);
  // 后端标了 ready 但天数缺失 → 仍按未就绪（不能出现「标着可用、却拿不到分母」的假就绪）
  strictEqual(sufficiencyView({ ready: true }).pending, true, 'ready=true 但两个天数字段都缺');
  strictEqual(sufficiencyView({ days_available: 5, ready: true }).pending, true, 'ready=true 但缺 required');
  strictEqual(sufficiencyView({ days_available: null, days_required_for_turnover: 2, ready: true }).pending, true, 'ready=true 但 days_available 缺失');
  const src = read(PAGE);
  ok(/suff\.pending && \(/.test(src), '未就绪才显示提示');
  ok(/\{SAMPLE_ACCUMULATING_TEXT\}|suff\.hint/.test(src), '提示文案来自 sufficiencyView');
});

// ================= 6. 点格子 → 证据（1 次点击，最多 20 条） =================
test('R6：点一次格子即到证据；条目最多列 20 条，多出的如实标出', () => {
  const items = Array.from({ length: 35 }, (_, i) => ({ title: `作品 ${i}`, rank: i + 1 }));
  const ev = cellEvidence({ form: 'manju', label: '漫剧', sources: ['iqiyi_anime'] }, cell({ items }));
  strictEqual(ev.itemsShown.length, ENTRIES_LIMIT);
  strictEqual(ev.items.length, 35);
  strictEqual(ev.itemsTruncated, true);
  strictEqual(ev.sources[0], 'iqiyi_anime');
  // 契约没给条目明细 → null（不是 []），页面明说「接口未提供条目明细」
  const none = cellEvidence({ form: 'manju', label: '漫剧', sources: [] }, cell());
  strictEqual(none.items, null);
  deepStrictEqual(none.itemsShown, []);
  // 给了但为空 → []（页面说「没有可列出的条目」）
  const empty = cellEvidence({ form: 'manju', label: '漫剧' }, cell({ items: [] }));
  strictEqual(empty.items.length, 0);
  strictEqual(empty.itemsTruncated, false);
  strictEqual(ENTRIES_LIMIT, 20);
  // 逐日换手率：非法日期/数值被过滤
  const byDay = cellEvidence({ form: 'manju', label: '漫剧' },
    cell({ turnover_by_day: [{ date: '2026-12-12', value: 0.05 }, { date: null, value: 1 }, { date: '2026-12-13', value: 'x' }] }));
  deepStrictEqual(byDay.turnoverByDay, [{ date: '2026-12-12', value: 0.05 }]);
  // 页面：点格子就是一次点击（onOpen 直接打开抽屉，没有中间页）
  const src = read(PAGE);
  ok(/onClick=\{onOpen\}/.test(src), '格子点击直接触发');
  ok(/setPicked\(\{ form, cell \}\)/.test(src), '点击即选中 → 抽屉');
  ok(/点击 1 次即到证据/.test(src), '抽屉里写明点击次数');
  ok(/\{ENTRIES_MISSING_TEXT\}/.test(src) && /\{ENTRIES_EMPTY_TEXT\}/.test(src), '条目缺失与为空的文案都要有');
});

test('R6：窗口 / 样本 / 天数缺值时显示「数据不足」而不是编日期', () => {
  strictEqual(windowText({ from: '2026-12-11', to: '2026-12-17' }), '2026-12-11 ~ 2026-12-17');
  strictEqual(windowText({ to: '2026-12-17' }), '截至 2026-12-17');
  strictEqual(windowText({ days: 7 }), '近 7 天');
  strictEqual(windowText(null), DATA_UNAVAILABLE_TEXT);
  strictEqual(windowText({}), DATA_UNAVAILABLE_TEXT);
  const ev = cellEvidence({ form: 'manju', label: '漫剧' }, cell());
  strictEqual(numberText(ev.cell.metrics.samples, '条'), '89 条');
  strictEqual(numberText(ev.cell.metrics.rank_churn), DATA_UNAVAILABLE_TEXT);
});

// ================= 7. R18：证据抽屉读 items（entries 只作兜底） =================
test('R18：只有 items 能渲染；只有 entries 也能渲染（兜底）；两者都没给才说「未提供」', () => {
  const ITEMS = [
    { title: '规则怪谈：第九层', platform: '爱奇艺', url: 'https://example.com/a', rank: 1, heat: 5321, date: '2026-12-17' },
    { title: '雾都异闻', platform: '爱奇艺', url: 'https://example.com/b', rank: 2, heat: null, date: '2026-12-17' },
  ];
  const form = { form: 'manju', label: '漫剧', sources: ['iqiyi_anime'] };

  // 1) 只有 items（定稿契约）→ 渲染
  const onlyItems = cellEvidence(form, cell({ items: ITEMS }));
  strictEqual(onlyItems.itemsSource, 'items');
  strictEqual(onlyItems.items.length, 2);
  strictEqual(onlyItems.itemsShown[0].title, '规则怪谈：第九层');
  // 定稿字段逐一可读：platform / rank / heat / date
  strictEqual(onlyItems.itemsShown[1].platform, '爱奇艺');
  strictEqual(onlyItems.itemsShown[1].rank, 2);
  strictEqual(onlyItems.itemsShown[1].heat, null);
  strictEqual(onlyItems.itemsShown[1].date, '2026-12-17');

  // 2) 只有 entries（旧别名）→ 也能渲染，但标记来源是 entries（不是主路径）
  const onlyEntries = cellEvidence(form, cell({ entries: ITEMS }));
  strictEqual(onlyEntries.itemsSource, 'entries');
  strictEqual(onlyEntries.items.length, 2);

  // 3) 两者同时给 → 以 items 为准（不许被旧别名覆盖）
  const both = cellEvidence(form, cell({ items: [ITEMS[0]], entries: ITEMS }));
  strictEqual(both.itemsSource, 'items');
  strictEqual(both.items.length, 1);
  strictEqual(both.itemsShown[0].title, '规则怪谈：第九层');

  // 4) 都没有 → null（不是 []），文案仍是「接口未提供条目明细」
  const neither = cellEvidence(form, cell());
  strictEqual(neither.itemsSource, 'none');
  strictEqual(neither.items, null);
  strictEqual(ENTRIES_MISSING_TEXT, '接口未提供条目明细，当前只能看到汇总');

  // 5) items 为空数组 → []（真实降级：给了但没条目）
  const emptyArr = cellEvidence(form, cell({ items: [] }));
  strictEqual(emptyArr.itemsSource, 'items');
  strictEqual(emptyArr.items.length, 0);
  strictEqual(emptyArr.itemsShown.length, 0);

  // 6) heat 为 null → 「—」，不是 0、不是「数据不足」
  strictEqual(itemHeatText(null), NOT_AVAILABLE_DASH);
  strictEqual(itemHeatText(undefined), NOT_AVAILABLE_DASH);
  strictEqual(itemHeatText(0), '0');
  strictEqual(itemHeatText(5321), '5321');
  strictEqual(itemHeatText(1234.5), '1,234.5');

  // 7) 源码层：items 必须先于 entries（entries 不许被当主路径）
  const lib = read(LIB);
  const iItems = lib.indexOf('if (Array.isArray(cell?.items)) return cell!.items!;');
  const iEntries = lib.indexOf('if (Array.isArray(cell?.entries)) return cell!.entries!;');
  ok(iItems > 0 && iEntries > iItems, 'cellItemRows 先读 items 再认 entries');
  // 页面只认 evidence.items*，不再有 evidence.entries*
  const page = read(PAGE);
  ok(/evidence\.items/.test(page), '页面读 items');
  ok(!/evidence\.entries/.test(page), '页面不再读 entries');
  // 页面每条渲染平台 / 名次 / 热度 / 日期，热度走 itemHeatText
  ok(/itemHeatText\(e\.heat\)/.test(page), '热度 null → 「—」');
  ok(/e\.platform/.test(page) && /e\.date/.test(page), '平台与日期上屏');
});

// ================= 8. 降级（404 不白屏） =================
test('R7：接口 404 / 空响应 → 「接口未就绪」，不白屏、不拿本地估算顶上', () => {
  strictEqual(isApiReady(null), false);
  strictEqual(isApiReady(undefined), false);
  strictEqual(isApiReady({}), false);
  strictEqual(isApiReady({ forms: [] }), false);
  strictEqual(isApiReady({ forms: [{ form: 'manju', cells: [] }] }), true);
  const src = read(PAGE);
  ok(/st === 404 \|\| st === 405/.test(src), '404 / 405 走降级');
  ok(/setNotReady\(true\)/.test(src), '降级状态');
  ok(/\{API_NOT_READY_TITLE\}/.test(src) && /\{API_NOT_READY_HINT\}/.test(src), '降级文案');
  ok(/data-demand="not-ready"/.test(src), '降级区块有稳定钩子（回归脚本按它断言）');
  // 降级时「不可得」区仍然渲染（接口没上线也要能看到不可得 4 项）
  const readyIdx = src.indexOf('notReady ? (');
  const unavIdx = src.indexOf('<UnavailablePanel');
  ok(readyIdx > 0 && unavIdx > readyIdx, '不可得区在任何状态分支之后');
});

// ================= 8. 分组与统计 =================
test('R8：格子按 L1 分组，组内保持契约顺序；统计总数与数据不足数', () => {
  const form = {
    form: 'manju', label: '漫剧',
    cells: [
      cell({ genre_l1: '悬疑灵异', genre_l2: '规则怪谈' }),
      cell({ genre_l1: '都市', genre_l2: '都市异能', metrics: { ...cell().metrics, turnover_top_n: 0.4 } }),
      cell({ genre_l1: '悬疑灵异', genre_l2: '民俗怪谈' }),
    ],
  };
  const groups = groupByL1(form);
  deepStrictEqual(groups.map(g => g.l1), ['悬疑灵异', '都市']);
  deepStrictEqual(groups[0].cells.map(c => c.genre_l2), ['规则怪谈', '民俗怪谈']);
  deepStrictEqual(formStats(form), { total: 3, insufficient: 2 });
  deepStrictEqual(formStats({ cells: [] }), { total: 0, insufficient: 0 });
  deepStrictEqual(formStats(null), { total: 0, insufficient: 0 });
  // 稳定 id：同形式同 L1 同 L2 唯一
  strictEqual(cellIdOf('manju', form.cells[0]), 'manju::悬疑灵异::规则怪谈');
  strictEqual(new Set(form.cells.map(c => cellIdOf('manju', c))).size, 3, '三个格子的 id 必须互不相同');
  // 同 L1 + 同 L2 的两格才会撞 id（这时页面用 key 去重，业务上不该出现）
  strictEqual(cellIdOf('manju', { genre_l1: '悬疑灵异', genre_l2: '规则怪谈' }),
    cellIdOf('manju', { genre_l1: '悬疑灵异', genre_l2: '规则怪谈' }));
  // 缺少 L1 → 归入「未归类」，不丢格
  strictEqual(groupByL1({ cells: [{ genre_l2: 'x' }] })[0].l1, '未归类');
});

// ================= 8a. 与后端真实实现对齐 =================
test('R8a：后端用 `gap` 时不得出现第五项「供给缺口」（别名归一，固定四项）', () => {
  // 后端 demand_map.py 的 UNAVAILABLE_ITEMS 实际 key 是 gap
  const backendShape = [
    { key: 'supply_total', label: '在架总量', reason: '平台 800 条硬封顶，全站在架量不可得' },
    { key: 'gap', label: '供给缺口', reason: '缺分母' },
    { key: 'vacancy_days', label: '空置时长', reason: '缺分母' },
    { key: 'revenue_share', label: '平台分账', reason: '无公开数据' },
  ];
  const out = unavailableItems(backendShape);
  strictEqual(out.length, 4, `必须正好四项，实际 ${out.map(u => u.key).join(',')}`);
  deepStrictEqual(out.map(u => u.label), ['在架总量', '供给缺口', '空置时长', '平台分账']);
  strictEqual(out.find(u => u.key === 'supply_gap').reason, '缺分母', '用后端给的原因');
  // 工作单契约的 supply_gap 同样四项
  strictEqual(unavailableItems([{ key: 'supply_gap', label: '供给缺口', reason: 'x' }]).length, 4);
  // 同时给 gap 与 supply_gap 也只算一项
  const dup = unavailableItems([{ key: 'gap', label: 'A', reason: 'a' }, { key: 'supply_gap', label: 'B', reason: 'b' }]);
  strictEqual(dup.length, 4, '同一项的两个 key 不能各占一行');
  // 真·新增项仍然追加
  strictEqual(unavailableItems([...backendShape, { key: 'episode_count', label: '短剧集数', reason: 'x' }]).length, 5);
});

test('R8a：后端真实来源 id 全部能翻成中文名（含带参数的 qidian_category:catid21）', () => {
  // 后端 FORMS 的 sources
  deepStrictEqual(sourceLabels(['iqiyi_anime']), ['爱奇艺漫剧榜']);
  deepStrictEqual(sourceLabels(['iqiyi_short', 'hongguo_hot_ai']), ['爱奇艺短剧榜', '红果（AI 热度榜）']);
  deepStrictEqual(sourceLabels(['qidian_yuepiao', 'qidian_newbook', 'qidian_category:catid21']),
    ['起点月票榜', '起点新书榜', '起点分类榜']);
  // 带参数的前缀来源不能把内部参数甩给用户
  ok(!sourceLabel('qidian_category:catid21').includes('catid21'));
  strictEqual(sourceLabel('qidian_category'), '起点分类榜');
  strictEqual(sourceLabel('brand_new_source'), 'brand_new_source', '未知来源原样显示');
});

// ================= 8b. 来源枚举不直接给用户 =================
test('R8b：来源枚举转中文名；未知来源原样显示（不猜、不丢）', () => {
  strictEqual(sourceLabel('iqiyi_anime'), '爱奇艺漫剧榜');
  strictEqual(sourceLabel('qidian'), '起点中文网');
  strictEqual(sourceLabel('hongguo'), '红果');
  strictEqual(sourceLabel('some_new_source'), 'some_new_source', '未知来源原样显示，不猜');
  strictEqual(sourceLabel(''), '');
  strictEqual(sourceLabel(null), '');
  deepStrictEqual(sourceLabels(['iqiyi_anime', '', null, 'qidian']), ['爱奇艺漫剧榜', '起点中文网']);
  deepStrictEqual(sourceLabels(null), []);
  const src = read(PAGE);
  // 热力图头部：先用 sourceLabels 转好再 join（变量名 sources 就是转换结果），不允许直接 join form.sources
  ok(/const sources = sourceLabels\(form\.sources\);/.test(src), '热力图头部的来源要先过 sourceLabels');
  ok(!/form\.sources[^\n]*\.join\(/.test(src), '不得直接 join 原始枚举');
  ok(/sourceLabels\(evidence\.sources\)/.test(src), '抽屉里的来源要走 sourceLabels');
  const lib = read(LIB);
  ok(/export const SOURCE_LABEL: Record<string, string> = \{/.test(lib), 'lib 里要有同源映射');
});

// ================= 9. 与其他页面隔离（W387：并入灵感页标签） =================
test('R9 / W387：需求地图并入灵感页标签——侧栏无一级项、旧 hash 仍可用', () => {
  const sidebar = read(new URL('../src/components/AppSidebar.tsx', import.meta.url));
  ok(!/key: 'demand-map'/.test(sidebar), '侧栏不再有「需求地图」一级项');
  ok(!/href: '#\/demand-map'/.test(sidebar), '侧栏不再链到独立页');
  ok(/'#\/inspiration'/.test(sidebar), '「灵感」仍是一级菜单');
  ok(/path === '\/inspiration' && currentPath === '\/demand-map'/.test(sidebar), '旧地址 #/demand-map 侧栏仍高亮「灵感」');
  ok(/'#\/inspiration'/.test(sidebar) && /'#\/drama'/.test(sidebar), '原有导航保留');

  // 路由：旧 hash 仍解析，落到灵感页并选中需求地图标签
  const page = read(new URL('../src/app/page.tsx', import.meta.url));
  ok(/if \(h === '\/demand-map' \|\| h === '\/demand-map\/'\)/.test(page), '旧路由分支保留');
  ok(/\(R\.name === 'inspiration-list' \|\| R\.name === 'demand-map'\)[\s\S]{0,120}<InspirationPage initialTab=\{R\.name === 'demand-map' \? 'demand-map' : undefined\} \/>/.test(page), '两个路由同一 JSX 槽位渲染灵感页（不重挂载）+ 需求地图标签');
  ok(!/R\.name === 'demand-map' && <DemandMapPage/.test(page), '不再独立渲染 <DemandMapPage />');
  ok(/R\.name === 'demand-map' && '灵感 · 需求地图'/.test(page), '面包屑「灵感 · 需求地图」保留');
  ok(/key=\{R\.name === 'demand-map' \? '\/inspiration' : routeInfo\.path\}/.test(page), '灵感页与旧地址共用实例（切标签不丢状态）');
  ok(!/import DemandMapPage from/.test(page), 'page.tsx 不再直接引用 DemandMapPage');
  ok(/\{R\.name === 'inspiration-detail' && <InspirationDetailPage id=\{R\.id\} \/>\}/.test(page), '灵感详情分支未被改动');
  ok(/\{R\.name === 'drama-list' && <DramaPage \/>\}/.test(page), '漫剧列表分支未被改动');

  // 灵感页标签
  const insp = read(new URL('../src/components/InspirationPage.tsx', import.meta.url));
  ok(/type TabKey = 'library' \| 'demand-map' \| 'naming' \| 'sources' \| 'runs'/.test(insp), 'TabKey 含 demand-map 与 naming（W396）');
  ok(/'library', label: '灵感库'[\s\S]*?'demand-map', label: '需求地图'[\s\S]*?'naming', label: '起名'[\s\S]*?'sources', label: '来源管理'[\s\S]*?'runs', label: '运行记录'/.test(insp), '标签顺序 灵感库|需求地图|起名|来源管理|运行记录');
  ok(/initialTab === 'demand-map' \? 'demand-map' : 'library'/.test(insp), '#/demand-map 默认需求地图；#/inspiration 默认灵感库');
  ok(/useState<TabKey>\(initialTab === 'demand-map'/.test(insp), '初始标签由路由决定');
  ok(/window\.location\.hash = '\/demand-map'/.test(insp) && /window\.location\.hash = '\/inspiration'/.test(insp), '标签 ↔ 地址同步（切走回 #/inspiration）');
  ok(/<DemandMapPage embedded \/>/.test(insp), '内嵌渲染 DemandMapPage embedded');
  ok(/tab !== 'demand-map' && <button className="btn-ghost" onClick=\{refreshCurrent\}>刷新<\/button>/.test(insp), '内嵌时隐藏外层重复刷新（地图自带）');

  // DemandMapPage：embedded 隐藏自带大标题，其余保留
  const cmp = read(PAGE);
  ok(/\{!embedded && <h1 className="headline-lg[^>]*>需求地图 · 候选空槽<\/h1>\}/.test(cmp), 'embedded 隐藏自带 h1');
  ok(/export default function DemandMapPage\(\{ embedded = false \}/.test(cmp), 'embedded 默认 false 保持独立页原样');
  ok(/回答一个问题：在我们能免费看到的榜单里/.test(cmp), '说明文字保留');
  ok(/近 \{d\} 天/.test(cmp), '1/7/30 天保留');
  ok(/\{loading \? '加载中…' : '刷新'\}/.test(cmp), '地图自身刷新保留');
  // 页面组件不引用灵感 / 漫剧的组件与 lib
  ok(!/InspirationPage|InspirationDetailPage|DramaPage|DramaWorkbenchPage/.test(cmp), '新页面不依赖现有页面组件');

  // API 只加一个只读 GET
  const apiSrc = read(API);
  ok(/demandMap: \(days = 7\) =>/.test(apiSrc), 'api 增加 demandMap');
  ok(/\/api\/demand-map\?days=/.test(apiSrc), '契约路径');
  ok(!/demand-map[^\n]*method:/.test(apiSrc), '只读，不带写方法');
});

test('R9：顶部口径条每次渲染都在（不随加载 / 报错 / 降级消失）', () => {
  ok(DEMAND_DISCLAIMER.includes('不代表全站供给') && DEMAND_DISCLAIMER.includes('空槽是候选'), DEMAND_DISCLAIMER);
  const src = read(PAGE);
  const i = src.indexOf('{DEMAND_DISCLAIMER}');
  const loadIdx = src.indexOf('{loading ? (');
  ok(i > 0 && loadIdx > i, '口径条在状态分支之前渲染');
  // 口径条文案取常量，不在页面里另写一份
  strictEqual((src.match(/只统计榜单可见条目/g) || []).length, 0, '页面不重复写死口径文案');
});
