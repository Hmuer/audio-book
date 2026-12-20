// 起名模块（灵感 · 起名 tab，W396）的纯展示/交互逻辑。
// 后端合同（W393，冻结）：
//   GET  /api/naming/kinds
//     -> { items: [{ kind, label, valid_filters: [...], quality_tier: 'core'|'trial', available_count,
//                    filter_options: { gender?: [...], era?: [...], tone?: [...] } }] }
//   POST /api/naming/generate
//     body { kind, count, gender?, era?, tone?, surname?, length?, exclude?: string[], seed? }
//     -> { candidates: [...], seed, naming_version, quality_tier }
// 本文件不写库、不付费；所有函数都是可单测的纯函数（tests/inspiration-naming-w396.test.mjs 镜像）。

export type NamingFilterKey = 'gender' | 'era' | 'tone' | 'surname' | 'length';

export interface NamingKind {
  kind: string;
  label?: string;
  valid_filters?: unknown;
  quality_tier?: string;
  available_count?: number;
  /** W395：后端下发的筛选取值（仅含该 kind valid_filters 对应的项；规范值是中文） */
  filter_options?: Record<string, unknown> | null;
  /** W397：该 kind 允许的字数范围 [min, max]；缺失/非法时前端回退 2–10 */
  length_range?: unknown;
}

export interface NamingSource {
  bank?: string;
  license?: string;
  book?: string;
  line?: string;
  quote?: string;
  type?: string;
  [k: string]: unknown;
}

export interface NamingCandidate {
  name: string;
  pinyin?: string;
  tone_pattern?: string;
  gender?: string | null;
  era?: string | null;
  tone?: string[] | string | null;
  length?: number;
  tags?: string[];
  source?: NamingSource | null;
  score?: number;
  why?: string;
  polyphone?: boolean | string | number | null;
}

export interface NamingKindsResp {
  items?: NamingKind[];
}

export interface NamingGenerateReq {
  kind: string;
  count: number;
  gender?: string;
  era?: string;
  tone?: string;
  surname?: string;
  length?: number;
  exclude?: string[];
  seed?: number;
}

export interface NamingGenerateResp {
  candidates?: NamingCandidate[];
  seed?: number;
  naming_version?: string;
  quality_tier?: string;
}

export type NamingFilterValues = Partial<Record<NamingFilterKey, string>>;

/** 筛选条里固定顺序（只渲染 kind.valid_filters 里有的项） */
export const NAMING_FILTER_ORDER: NamingFilterKey[] = ['gender', 'era', 'tone', 'surname', 'length'];

export const NAMING_FILTER_LABEL: Record<NamingFilterKey, string> = {
  gender: '性别',
  era: '年代',
  tone: '气质',
  surname: '姓氏',
  length: '字数',
};

/** 数量固定 10 / 20 / 30（用户与设计已定） */
export const NAMING_COUNT_OPTIONS = [10, 20, 30];

/** 试运行小标（quality_tier === 'trial'） */
export const NAMING_TRIAL_TEXT = '试运行';

/** 复制反馈文案 */
export const NAMING_COPIED_TEXT = '已复制';

/** 后端未部署 / 路由未注册时的可读错误态文案 */
export const NAMING_UNREADY_TITLE = '起名服务未就绪';
export const NAMING_UNREADY_DESC = '起名接口尚未上线或当前不可用；部署后刷新页面即可使用。';

/** 后端未提供 label 时的兜底（正常应以后端 label 为准） */
export const NAMING_KIND_LABEL_FALLBACK: Record<string, string> = {
  P: '人名',
  SECT: '宗门/门派',
  ORG: '组织/公司',
  PET: '宠物',
  BEAST: '妖兽/怪兽',
  PLACE: '地名',
  SKILL: '功法/技能',
  ITEM: '法宝/道具',
  TITLE: '称号',
  WORK: '书名/剧名',
};

/**
 * W395：没有 filter_options 时的兼容兜底（旧后端）。按 W396 原写死的取值
 * （male/female、modern/ancient/xianxia）；新后端应始终下发 filter_options，
 * 前端用其中的中文规范值（男/女/中性、古风/现代/民国、按 kind 的气质词表）。
 */
export const NAMING_GENDER_OPTIONS: { value: string; label: string }[] = [
  { value: '', label: '不限' },
  { value: 'male', label: '男' },
  { value: 'female', label: '女' },
];

export const NAMING_ERA_OPTIONS: { value: string; label: string }[] = [
  { value: '', label: '不限' },
  { value: 'modern', label: '现代' },
  { value: 'ancient', label: '古代' },
  { value: 'xianxia', label: '仙侠' },
];

export function namingGenderLabel(v?: string | null): string {
  const s = String(v ?? '').trim();
  if (!s) return '';
  const low = s.toLowerCase();
  if (low === 'male') return '男';
  if (low === 'female') return '女';
  if (low === 'unknown') return '';
  return s;
}

export function namingEraLabel(v?: string | null): string {
  const s = String(v ?? '').trim();
  if (!s) return '';
  const low = s.toLowerCase();
  if (low === 'modern') return '现代';
  if (low === 'ancient') return '古风';
  if (low === 'xianxia') return '仙侠';
  return s;
}

/** quality_tier === 'trial' 才显示「试运行」；未知/缺失不标，避免假精确 */
export function namingTrial(tier?: string | null): boolean {
  return String(tier ?? '').trim().toLowerCase() === 'trial';
}

/**
 * W395：取某 kind 的 `filter_options[key]` 枚举（非空数组，去空/去重，保持后端顺序）。
 * 仅 gender/era/tone 支持枚举；surname/length 不是枚举（返回空数组）。
 */
export function namingFilterChoices(
  kind: NamingKind | null | undefined,
  key: NamingFilterKey,
): string[] {
  if (key !== 'gender' && key !== 'era' && key !== 'tone') return [];
  const raw = kind?.filter_options;
  if (!raw || typeof raw !== 'object') return [];
  const arr = (raw as Record<string, unknown>)[key];
  if (!Array.isArray(arr)) return [];
  const out: string[] = [];
  for (const x of arr) {
    const s = String(x ?? '').trim();
    if (s && !out.includes(s)) out.push(s);
  }
  return out;
}

/**
 * 下拉型筛选项的选项；返回 null 表示该筛选项用输入框。
 * W395：
 * - gender / era / tone：优先用 kind.filter_options[key]（第一项固定「不限」，
 *   其余 value/label 都用后端中文规范值，避免 tone 传词表外的词被 400）；
 * - gender / era 没有 filter_options 时回退旧写死选项；
 * - tone 没有 filter_options 时退回输入框（兼容旧后端）；
 * - surname / length 始终输入框（length 2–10）。
 */
export function namingFilterOptions(
  kind: NamingKind | null | undefined,
  key: NamingFilterKey,
): { value: string; label: string }[] | null {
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

/** W395：available_count 达到上限（P 类给 20000 上界）时不显示假精确的上限数字 */
export const NAMING_AVAILABLE_CAP = 20000;
export const NAMING_AVAILABLE_CAP_TEXT = '候选充足';

export function namingAvailabilityText(count?: unknown): string {
  if (typeof count !== 'number' || !Number.isFinite(count)) return '';
  if (count >= NAMING_AVAILABLE_CAP) return NAMING_AVAILABLE_CAP_TEXT;
  return `可用 ${count} 个`;
}

/** W397：未给 length_range 时的兜底字数范围（旧后端 / 字段缺失） */
export const NAMING_DEFAULT_LENGTH_RANGE: [number, number] = [2, 10];

/** W397：取 kind.length_range（两个整数且 min<=max 才认），否则回退 2–10 */
export function namingLengthRange(kind: NamingKind | null | undefined): [number, number] {
  const raw = kind?.length_range;
  if (Array.isArray(raw) && raw.length === 2) {
    const lo = Number(raw[0]);
    const hi = Number(raw[1]);
    if (Number.isInteger(lo) && Number.isInteger(hi) && lo >= 1 && hi >= lo) return [lo, hi];
  }
  return [NAMING_DEFAULT_LENGTH_RANGE[0], NAMING_DEFAULT_LENGTH_RANGE[1]];
}

/** 字数校验提示文案（范围单值时不说「3–3」） */
export function namingLengthRuleText(range: [number, number]): string {
  return range[0] === range[1] ? `字数只能是 ${range[0]} 字` : `字数需为 ${range[0]}–${range[1]} 的整数`;
}

/** 空值=不限，不算非法；非空必须是范围内整数 */
export function namingLengthInvalid(raw: unknown, range: [number, number]): boolean {
  const s = String(raw ?? '').trim();
  if (!s) return false;
  const n = Number(s);
  return !(Number.isInteger(n) && n >= range[0] && n <= range[1]);
}

/**
 * 把 kind.valid_filters 归一成固定顺序的已知筛选项。
 * 合同里是字符串数组（'gender' 等）；同时容忍对象元素 {key|name}，未知项忽略，
 * 这样后端多给字段/换 shape 时页面不会崩，也不会渲染无效项。
 */
export function namingFilterKeys(validFilters: unknown): NamingFilterKey[] {
  const arr = Array.isArray(validFilters) ? validFilters : [];
  const found = new Set<string>();
  for (const x of arr) {
    if (typeof x === 'string') {
      found.add(x.trim());
    } else if (x && typeof x === 'object') {
      const rec = x as Record<string, unknown>;
      const k = typeof rec.key === 'string' ? rec.key : (typeof rec.name === 'string' ? rec.name : '');
      if (k) found.add(k.trim());
    }
  }
  return NAMING_FILTER_ORDER.filter(k => found.has(k));
}

/**
 * 组装 POST /api/naming/generate 请求体。
 * - 只带上 kind.valid_filters 允许的筛选项（无效项即使有值也不发）；
 * - 空字符串不发；length 转整数（2..10 之外忽略）；exclude 去重/去空；
 * - exclude / seed 为空时不发。
 */
export function buildNamingGenerateBody(input: {
  kind: string;
  count: number;
  validFilters?: unknown;
  filters?: NamingFilterValues;
  exclude?: string[];
  seed?: number;
}): NamingGenerateReq {
  const body: NamingGenerateReq = {
    kind: String(input.kind ?? '').trim(),
    count: Number(input.count),
  };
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
  const exclude: string[] = [];
  for (const x of Array.isArray(input.exclude) ? input.exclude : []) {
    const s = String(x ?? '').trim();
    if (s && !exclude.includes(s)) exclude.push(s);
  }
  if (exclude.length) body.exclude = exclude;
  if (typeof input.seed === 'number' && Number.isFinite(input.seed)) body.seed = input.seed;
  return body;
}

/** generate 响应里的候选：过滤掉非对象 / 缺 name 的脏项，不因后端脏数据崩页面 */
export function namingCandidatesOf(resp: unknown): NamingCandidate[] {
  const arr = (resp as NamingGenerateResp | null | undefined)?.candidates;
  if (!Array.isArray(arr)) return [];
  const out: NamingCandidate[] = [];
  for (const c of arr) {
    if (!c || typeof c !== 'object') continue;
    const name = String((c as NamingCandidate).name ?? '').trim();
    if (!name) continue;
    out.push({ ...(c as NamingCandidate), name });
  }
  return out;
}

/** W395/W400 真实数据核对：后端 tags 会带内部备注/命名空间标签，这些不是用户标签，不渲染 */
export const NAMING_INTERNAL_TAGS = ['polyphone', 'used_name_avoided'];
/** W400：候选 tags 里还有 `era:<值>` / `tone:<值>` 等带命名空间的内部标签（字段本身已有性别/年代/气质） */
export const NAMING_INTERNAL_TAG_RE = /^(?:era|tone|gender|kind|length):/i;

/**
 * 卡片标签：性别 → 年代 → 气质 → tags，去重、去空。
 * 性别/年代字段没有值的类型（功法/法宝等）不硬凑。
 */
export function namingCandidateTags(c: NamingCandidate | null | undefined): string[] {
  const out: string[] = [];
  const add = (v: unknown) => {
    const s = String(v ?? '').trim();
    if (s && !out.includes(s)) out.push(s);
  };
  add(namingGenderLabel(c?.gender));
  add(namingEraLabel(c?.era));
  const tones = Array.isArray(c?.tone) ? c?.tone : (typeof c?.tone === 'string' ? [c?.tone] : []);
  for (const t of tones) add(t);
  const tags = Array.isArray(c?.tags) ? c?.tags : (typeof c?.tags === 'string' ? [c?.tags] : []);
  const internal = new Set(NAMING_INTERNAL_TAGS.map(x => x.toLowerCase()));
  for (const t of tags) {
    const s = String(t ?? '').trim();
    if (!s || internal.has(s.toLowerCase()) || NAMING_INTERNAL_TAG_RE.test(s)) continue;
    add(s);
  }
  return out;
}

/**
 * 出处/来源行：只在诗词类来源出现（有 book/line 或 bank/type 明显是诗词库/典籍），
 * 非诗词来源（self-built / internal / 词根表等）返回空串，页面不占位。
 */
export function namingSourceLine(c: NamingCandidate | null | undefined): string {
  const s = c?.source;
  if (!s || typeof s !== 'object') return '';
  const str = (v: unknown) => (typeof v === 'string' ? v.trim() : '');
  const bank = str(s.bank);
  const book = str(s.book);
  const line = str(s.line) || str(s.quote);
  const license = str(s.license);
  const type = `${str(s.type)} ${str(s.kind)} ${str(s.category)}`.trim();
  const marker = `${bank} ${type}`;
  // 「词根表」「self-built」这类非诗词来源即使名称里带「词」也不算诗词出处
  if (/词根|root|fantasy|self-built|internal|builtin|corpus|语料|权重|模板/i.test(marker)) return '';
  const poetry = !!book || !!line
    || /诗词|唐诗|宋诗|宋词|唐词|五代词|词牌|词选|诗经|楚辞|论语|周易|古文|典籍|乐府|诗|poetry|shijing|chuci|tangshi|songci|poem/i.test(marker)
    || ['poem', 'poetry', 'shi', 'ci'].includes(type.toLowerCase());
  if (!poetry) return '';
  const body = [bank, book, line ? `「${line}」` : ''].filter(Boolean).join(' · ');
  if (!body) return '';
  return license ? `出处：${body}（${license}）` : `出处：${body}`;
}

/** 锁定项置顶、其余保持原顺序（稳定排序，不改变同组内相对次序） */
export function sortLockedFirst<T extends { name: string }>(list: T[], lockedNames: Iterable<string>): T[] {
  const set = new Set<string>();
  for (const n of lockedNames) set.add(String(n));
  return list
    .map((item, index) => ({ item, index }))
    .sort((a, b) => (Number(set.has(b.item.name)) - Number(set.has(a.item.name))) || (a.index - b.index))
    .map(x => x.item);
}

/**
 * 合并「锁定的旧候选 + 新生成候选」：锁定置顶、按 name 去重、最多 count 个。
 * 锁定项永远不被新候选替换（即使新候选里出现同名也会被去重掉）。
 */
export function mergeLockedCandidates<T extends { name: string }>(
  locked: T[],
  fresh: T[],
  count: number,
): T[] {
  const out: T[] = [];
  const seen = new Set<string>();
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

/** 后端未部署/路由未注册（404/405/501 或 Not Found）→ 可读的「起名服务未就绪」态，而不是裸错误 */
export function isNamingUnavailable(e: unknown): boolean {
  const status = Number((e as { status?: unknown } | null)?.status);
  if (status === 404 || status === 405 || status === 501) return true;
  const msg = String((e as { message?: unknown } | null)?.message ?? e ?? '');
  return /HTTP (404|405|501)\b/.test(msg) || /Not Found/i.test(msg);
}

/** 复制到剪贴板：优先 navigator.clipboard，失败回退到临时 textarea + execCommand */
export async function copyToClipboard(text: string): Promise<boolean> {
  const value = String(text ?? '');
  if (!value) return false;
  try {
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(value);
      return true;
    }
  } catch { /* 回退 */ }
  try {
    if (typeof document === 'undefined') return false;
    const ta = document.createElement('textarea');
    ta.value = value;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    const ok = typeof document.execCommand === 'function' ? document.execCommand('copy') : false;
    document.body.removeChild(ta);
    return ok;
  } catch {
    return false;
  }
}
