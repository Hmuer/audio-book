/**
 * 需求地图（候选空槽）· 纯逻辑
 *
 * 契约：GET /api/demand-map?days=7（后端 W303 同期实现，形状已冻结，前端不改）
 * 口径文档：docs/research/demand-map-20261217/mvp.md
 *
 * 三条硬纪律（写在代码里，别被后来的改动抹掉）：
 * 1. `null` 是「没采到」，不是「0」。任何指标为 null 一律显示「数据不足」，不许回落成 0。
 * 2. 不可得项（在架总量 / 供给缺口 / 空置时长 / 平台分账）永远显示「—」+ 原因，不许估算。
 * 3. 近似指标必须带「近似」标记与 tooltip（文案取契约的 legend，不自己编）。
 */

/* ---------------- 契约类型 ---------------- */

export interface DemandCellMetrics {
  top_n?: number | null;
  turnover_top_n?: number | null;
  new_faces?: number | null;
  heat_median?: number | null;
  rank_churn?: number | null;
  samples?: number | null;
  days?: number | null;
}

export interface DemandCell {
  genre_l1: string;
  genre_l2: string;
  metrics?: DemandCellMetrics;
  quality?: { approx?: boolean; note?: string } | null;
  /** 定稿契约：格子证据里的条目明细（最多 20 条，按 rank 升序；无数据时空数组） */
  items?: Array<Record<string, any>> | null;
  /** 旧别名：后端为兼容临时给的同值字段（W303 当时的扩展点），后端清理后会删，只做兜底 */
  entries?: Array<Record<string, any>> | null;
}

export interface DemandForm {
  form: string;
  label: string;
  sources?: string[];
  cells?: DemandCell[];
}

export interface DemandUnavailable {
  key: string;
  label: string;
  reason: string;
}

export interface DemandLegend {
  turnover_top_n?: string;
  new_faces?: string;
  [k: string]: string | undefined;
}

export interface DemandMapResp {
  generated_at?: string | null;
  window?: { days?: number | null; from?: string | null; to?: string | null } | null;
  sufficiency?: { days_available?: number | null; days_required_for_turnover?: number | null; ready?: boolean | null } | null;
  forms?: DemandForm[] | null;
  unavailable?: DemandUnavailable[] | null;
  legend?: DemandLegend | null;
}

/* ---------------- 口径文案 ---------------- */

/** 顶部固定口径条（口径文档 §8 原文） */
export const DEMAND_DISCLAIMER = '只统计榜单可见条目，不代表全站供给；空槽是候选，不是真空。';
/** 数据不足的统一显示文案：null 一律用它，不出现 0 */
export const DATA_UNAVAILABLE_TEXT = '数据不足';
/** 不可得区域的固定显示符号 */
export const NOT_AVAILABLE_DASH = '—';
export const APPROX_BADGE_TEXT = '近似';
export const SAMPLE_ACCUMULATING_TEXT = '样本积累中，当前仅能做分布观察';
export const API_NOT_READY_TITLE = '需求地图接口未就绪';
export const API_NOT_READY_HINT = '页面已就绪，后端接口上线后会自动显示数据；当前不显示任何估算值。';
export const ENTRIES_MISSING_TEXT = '接口未提供条目明细，当前只能看到汇总';
export const ENTRIES_EMPTY_TEXT = '该格子没有可列出的条目';

/** 「不可得」四项：契约没给时也必须显性列出（口径文档 §1.2） */
export const UNAVAILABLE_FALLBACK: DemandUnavailable[] = [
  { key: 'supply_total', label: '在架总量', reason: '平台只给榜单，无全站总量' },
  { key: 'supply_gap', label: '供给缺口', reason: '没有分母，无法计算缺口' },
  { key: 'vacancy_days', label: '空置时长', reason: '无历史在架快照，无法计算空置时长' },
  { key: 'revenue_share', label: '平台分账', reason: '平台不公开，本图不含收益推算' },
];

/**
 * 同一项的后端别名。工作单契约写 `supply_gap`，后端实际实现用 `gap` ——
 * 不做别名会产生第五项「供给缺口」，违反「固定四项」。以工作单契约为准，别名映射过去。
 */
export const UNAVAILABLE_KEY_ALIAS: Record<string, string> = {
  gap: 'supply_gap',
  supply_total_capped: 'supply_total',
};

/** 契约没给 legend 时的兜底（口径文档 §8 原文，不编新口径） */
export const LEGEND_FALLBACK: Record<string, string> = {
  turnover_top_n: '分母是榜位不是作品总量；统一取该格按名次前 20 条，非全榜。',
  new_faces: '只统计新上架 ID；题材抓取失败计入未归类。',
};

/* ---------------- 指标选择与格式 ---------------- */

/** 格子颜色用的指标优先级：先换手率，再新面孔（任务 R1；其它指标不上色） */
export const HEAT_METRIC_ORDER = ['turnover_top_n', 'new_faces'] as const;
export type HeatMetricKey = (typeof HEAT_METRIC_ORDER)[number];

export interface HeatMetric {
  key: HeatMetricKey;
  value: number;
}

function finiteOrNull(v: unknown): number | null {
  const n = Number(v);
  return v == null || v === '' || !Number.isFinite(n) ? null : n;
}

/** 取格子的上色指标：按优先级取第一个「有值」的；都为 null → null（= 数据不足） */
export function heatMetricOf(cell: DemandCell | null | undefined): HeatMetric | null {
  const m = cell?.metrics;
  if (!m) return null;
  for (const key of HEAT_METRIC_ORDER) {
    const v = finiteOrNull(m[key]);
    if (v != null) return { key, value: v };
  }
  return null;
}

/** 格子的展示态：有上色指标 → data；否则 insufficient（斜纹 + 数据不足） */
export function cellState(cell: DemandCell | null | undefined): 'data' | 'insufficient' {
  return heatMetricOf(cell) ? 'data' : 'insufficient';
}

/**
 * 热力档位 1–4。换手率按 0–1 的 abs 阈值，新面孔按条数阈值。
 * 阈值只用于「同形式内部相对高低」，页面颜色不表达机会大小。
 */
export function heatLevelOf(metric: HeatMetric | null): 0 | 1 | 2 | 3 | 4 {
  if (!metric) return 0;
  const v = metric.value;
  if (metric.key === 'turnover_top_n') {
    const pct = v <= 1 ? v * 100 : v;   // 0.35 与 35 都当 35% 处理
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

/** 热力档位 → 内联样式（浅到深，单一冷色相；不表达好坏） */
export function heatStyleOf(level: 0 | 1 | 2 | 3 | 4): { background: string; color: string } {
  const alpha = level === 1 ? 0.10 : level === 2 ? 0.18 : level === 3 ? 0.28 : 0.38;
  return { background: `rgba(var(--accent-cold),${alpha})`, color: 'rgb(var(--ink-900))' };
}

/** 数据不足格子的斜纹（斜纹 + 无底色，不用 0 填充） */
export function insufficientStyle(): { backgroundImage: string; color: string } {
  return {
    backgroundImage: 'repeating-linear-gradient(135deg, rgba(var(--ink-500),0.20) 0 4px, transparent 4px 8px)',
    color: 'rgb(var(--ink-600))',
  };
}

/** 指标值 → 展示文案。null / 非法 → 「数据不足」，绝不显示 0 */
export function metricText(key: HeatMetricKey, value: unknown): string {
  const v = finiteOrNull(value);
  if (v == null) return DATA_UNAVAILABLE_TEXT;
  if (key === 'turnover_top_n') {
    const pct = v <= 1 ? v * 100 : v;
    return `${pct.toFixed(1)}%`;
  }
  return `${Math.round(v)} 条`;
}

/** 通用数字（样本数 / 天数 / 热度中位数）：null → 「数据不足」 */
export function numberText(value: unknown, unit = ''): string {
  const v = finiteOrNull(value);
  if (v == null) return DATA_UNAVAILABLE_TEXT;
  const s = Number.isInteger(v) ? String(v) : v.toLocaleString('zh-CN', { maximumFractionDigits: 1 });
  return unit ? `${s} ${unit}` : s;
}

/** 近似标记：只认 quality.approx === true（严格 true，字符串 'true' 不算） */
export function isApprox(cell: DemandCell | null | undefined): boolean {
  return cell?.quality?.approx === true;
}

/** 当前格子的口径 tooltip：取契约 legend（按上色指标），没有就走兜底 */
export function legendOf(key: HeatMetricKey, legend: DemandLegend | null | undefined): string {
  const fromApi = legend?.[key];
  if (typeof fromApi === 'string' && fromApi.trim()) return fromApi.trim();
  return LEGEND_FALLBACK[key];
}

/* ---------------- 数据充分性 ---------------- */

export interface SufficiencyView {
  /** 是否未就绪 */
  pending: boolean;
  /** 主文案：N 天数据 · 换手率需 M 天 */
  text: string;
  /** 未就绪时的温和提示 */
  hint: string;
}

export function sufficiencyView(s: DemandMapResp['sufficiency'] | null | undefined): SufficiencyView {
  const days = finiteOrNull(s?.days_available);
  const need = finiteOrNull(s?.days_required_for_turnover);
  const readyFlag = s?.ready === true;               // 严格 true；缺失按未就绪处理（fail-closed）
  // 三个条件缺一不可：后端标 ready、两个天数字段都在、天数真的够。
  // 只信 ready 会导致「标着换手率可用、却拿不到分母」的假就绪。
  const ready = readyFlag && days != null && need != null && days >= need;
  const parts: string[] = [];
  parts.push(days == null ? `数据天数：${DATA_UNAVAILABLE_TEXT}` : `已积累 ${days} 天数据`);
  parts.push(need == null ? `换手率需要天数：${DATA_UNAVAILABLE_TEXT}` : `换手率需要 ${need} 天`);
  return { pending: !ready, text: parts.join(' · '), hint: ready ? '' : SAMPLE_ACCUMULATING_TEXT };
}

/* ---------------- 三张图（不合并） ---------------- */

/** 形式顺序固定：漫剧 → 短剧 → 小说（后端 key 是 short_drama；live_short 是别名） */
export const FORM_ORDER = ['manju', 'short_drama', 'novel'] as const;
/** 形式 key 别名：不同版本用词不同，归一后再排序，否则短剧会掉到最后 */
export const FORM_ALIAS: Record<string, string> = {
  live_short: 'short_drama',
  duanju: 'short_drama',
  manhua: 'manju',
};
export function canonicalForm(form: string): string {
  const k = String(form ?? '').trim();
  return FORM_ALIAS[k] || k;
}

export function orderedForms(forms: DemandForm[] | null | undefined): DemandForm[] {
  const list = Array.isArray(forms) ? forms.filter(f => f && typeof f.form === 'string') : [];
  const rank = (f: DemandForm) => {
    const i = (FORM_ORDER as readonly string[]).indexOf(canonicalForm(f.form));
    return i < 0 ? FORM_ORDER.length : i;
  };
  return list.slice().sort((a, b) => rank(a) - rank(b));
}

/** 按 L1 分组（行组），组内 L2 顺序保持契约给的顺序 */
export function groupByL1(form: DemandForm | null | undefined): Array<{ l1: string; cells: DemandCell[] }> {
  const cells = Array.isArray(form?.cells) ? form!.cells : [];
  const out: Array<{ l1: string; cells: DemandCell[] }> = [];
  const idx = new Map<string, number>();
  for (const c of cells) {
    const l1 = String(c?.genre_l1 ?? '未归类');
    if (!idx.has(l1)) { idx.set(l1, out.length); out.push({ l1, cells: [] }); }
    out[idx.get(l1)!].cells.push(c);
  }
  return out;
}

/** 格子数量统计：总数 / 数据不足数 */
export function formStats(form: DemandForm | null | undefined): { total: number; insufficient: number } {
  const cells = Array.isArray(form?.cells) ? form!.cells : [];
  return { total: cells.length, insufficient: cells.filter(c => cellState(c) === 'insufficient').length };
}

/**
 * 来源枚举 → 中文名。契约 `sources` 给的是内部 id（如 `iqiyi_anime`），
 * 界面上不许直接甩内部枚举给用户（与全站「不显示内部主键」一致）。
 * 未知来源原样显示，不猜、不丢。
 */
export const SOURCE_LABEL: Record<string, string> = {
  // 后端 demand_map.py 的 FORMS 实际用的 id
  iqiyi_anime: '爱奇艺漫剧榜',
  iqiyi_short: '爱奇艺短剧榜',
  hongguo_hot_ai: '红果（AI 热度榜）',
  qidian_yuepiao: '起点月票榜',
  qidian_newbook: '起点新书榜',
  // 兼容其它写法
  hongguo: '红果',
  qidian: '起点中文网',
  fanqie: '番茄小说',
  baidu_hot: '百度热搜',
  yangguang: '央广',
};
/** 带参数的来源 id（如 `qidian_category:catid21`）：按前缀归类，不把内部参数甩给用户 */
export const SOURCE_PREFIX_LABEL: Array<[string, string]> = [
  ['qidian_category', '起点分类榜'],
];
export function sourceLabel(source: string): string {
  const key = String(source ?? '').trim();
  if (!key) return '';
  const hit = SOURCE_LABEL[key];
  if (hit) return hit;
  for (const [prefix, label] of SOURCE_PREFIX_LABEL) {
    if (key === prefix || key.startsWith(`${prefix}:`)) return label;
  }
  return key;
}
export function sourceLabels(list: string[] | null | undefined): string[] {
  return (Array.isArray(list) ? list : []).map(sourceLabel).filter(Boolean);
}

/** 稳定格子 id（前端用于选中态与 aria，不改契约主键规则） */
export function cellIdOf(form: string, cell: DemandCell): string {
  return `${form}::${cell.genre_l1}::${cell.genre_l2}`;
}

/* ---------------- 不可得 ---------------- */

/**
 * 「不可得」四项：契约给了就按契约，缺的用兜底补齐（顺序固定，永远四项齐全）。
 * 契约里多出来的项也显示（后端新增不可得项时前端无需改动）。
 */
export function unavailableItems(list: DemandUnavailable[] | null | undefined): DemandUnavailable[] {
  const raw = Array.isArray(list) ? list.filter(u => u && typeof u.key === 'string') : [];
  // 先把别名归一到契约 key（gap → supply_gap），再按 key 取；同一个 key 只保留第一次出现的
  const given: DemandUnavailable[] = [];
  const seen = new Set<string>();
  for (const u of raw) {
    const key = UNAVAILABLE_KEY_ALIAS[u.key] || u.key;
    if (seen.has(key)) continue;
    seen.add(key);
    given.push({ ...u, key });
  }
  const byKey = new Map(given.map(u => [u.key, u]));
  const out: DemandUnavailable[] = UNAVAILABLE_FALLBACK.map(f => {
    const hit = byKey.get(f.key);
    if (!hit) return f;
    return {
      key: f.key,
      label: String(hit.label || f.label),
      reason: String(hit.reason || f.reason),
    };
  });
  const known = new Set(UNAVAILABLE_FALLBACK.map(f => f.key));
  for (const u of given) {
    if (!known.has(u.key)) out.push({ key: u.key, label: String(u.label || u.key), reason: String(u.reason || '') });
  }
  return out;
}

/* ---------------- 证据 ---------------- */

export const ENTRIES_LIMIT = 20;

/** 条目明细原始数组：以 items 为主，entries 只作旧别名兜底；两者都没给 → null（不是 []） */
export function cellItemRows(cell: DemandCell | null | undefined): Array<Record<string, any>> | null {
  if (Array.isArray(cell?.items)) return cell!.items!;
  if (Array.isArray(cell?.entries)) return cell!.entries!;
  return null;
}

/** 明细实际来自哪个字段：items（定稿）/ entries（旧别名）/ none —— 供断言与排障 */
export function cellItemsSource(cell: DemandCell | null | undefined): 'items' | 'entries' | 'none' {
  if (Array.isArray(cell?.items)) return 'items';
  if (Array.isArray(cell?.entries)) return 'entries';
  return 'none';
}

/** 单条热度：null → 「—」（不是 0；条目本身是真实的，不该说「数据不足」） */
export function itemHeatText(value: unknown): string {
  const v = finiteOrNull(value);
  if (v == null) return NOT_AVAILABLE_DASH;
  return Number.isInteger(v) ? String(v) : v.toLocaleString('zh-CN', { maximumFractionDigits: 1 });
}

export interface CellEvidence {
  form: string;
  formLabel: string;
  sources: string[];
  cell: DemandCell;
  /** 条目明细；null = 后端没给（接口未提供），[] = 给了但为空 */
  items: Array<Record<string, any>> | null;
  itemsShown: Array<Record<string, any>>;
  itemsTruncated: boolean;
  itemsSource: 'items' | 'entries' | 'none';
  /** 逐日换手率（契约外扩展点，按日展示证据） */
  turnoverByDay: Array<{ date: string; value: number }>;
}

/** 点格子得到的证据：来源榜单 / 日期窗口 / 样本条数 / 条目（最多 20 条） */
export function cellEvidence(
  form: DemandForm,
  cell: DemandCell,
  resp?: Pick<DemandMapResp, 'window' | 'legend'> | null,
): CellEvidence {
  const raw = cellItemRows(cell);
  const itemsSource = cellItemsSource(cell);
  const shown = raw ? raw.slice(0, ENTRIES_LIMIT) : [];
  const byDayRaw = (cell as any)?.turnover_by_day;
  const turnoverByDay = Array.isArray(byDayRaw)
    ? byDayRaw
        .filter((x: any) => x && typeof x.date === 'string' && Number.isFinite(Number(x.value)))
        .slice(0, 31)
        .map((x: any) => ({ date: String(x.date), value: Number(x.value) }))
    : [];
  return {
    form: form.form,
    formLabel: form.label || form.form,
    sources: Array.isArray(form.sources) ? form.sources.filter(Boolean) : [],
    cell,
    items: raw,
    itemsShown: shown,
    itemsTruncated: !!raw && raw.length > ENTRIES_LIMIT,
    itemsSource,
    turnoverByDay,
  };
}

/** 证据里「窗口日期」文案：有 from/to 才写，缺就写数据不足 */
export function windowText(w: DemandMapResp['window'] | null | undefined): string {
  const from = String(w?.from || '').trim();
  const to = String(w?.to || '').trim();
  if (from && to) return `${from} ~ ${to}`;
  if (to) return `截至 ${to}`;
  const days = finiteOrNull(w?.days);
  return days == null ? DATA_UNAVAILABLE_TEXT : `近 ${days} 天`;
}

/** 数据是否可用（404 / 空响应 → 接口未就绪） */
export function isApiReady(resp: DemandMapResp | null | undefined): boolean {
  if (!resp || typeof resp !== 'object') return false;
  return Array.isArray(resp.forms) && resp.forms.length > 0;
}