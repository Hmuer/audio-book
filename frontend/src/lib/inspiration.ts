// 灵感模块的纯展示逻辑：状态 chip 映射、阶段/触发方式文案、蓝海度换算。
// 供 InspirationPage / InspirationDetailPage 复用；tests/inspiration-status.test.mjs
// 同步拷贝本文件的映射做回归。
import type { InspirationStatus } from './api';

export type Tone = 'cold' | 'ok' | 'warn' | 'muted';

/** 灵感状态 → 中文文案 + 语义色（PS §5.1：new=cold、adopted=ok、rejected/superseded=muted） */
export const INSPIRATION_STATUS: Record<InspirationStatus, { label: string; tone: Tone }> = {
  new: { label: '待评估', tone: 'cold' },
  adopted: { label: '已采用', tone: 'ok' },
  rejected: { label: '已淘汰', tone: 'muted' },
  superseded: { label: '已替代', tone: 'muted' },
};

/** tone → chip 的背景/前景（全部来自 CSS token，禁止 hex） */
export function toneChipStyle(tone: Tone): { background: string; color: string } {
  if (tone === 'cold') return { background: 'rgba(var(--status-info-bg),0.12)', color: 'rgb(var(--status-info-fg))' };
  if (tone === 'ok') return { background: 'rgba(var(--status-success-bg),0.12)', color: 'rgb(var(--status-success-fg))' };
  if (tone === 'warn') return { background: 'rgba(var(--status-warn-bg),0.14)', color: 'rgb(var(--status-warn-fg))' };
  return { background: 'rgba(var(--status-muted-bg),0.12)', color: 'rgb(var(--status-muted-fg))' };
}

/** 运行状态 → 文案 + 语义色（running=synth、success=success、failed=error、
 *  skipped=「无新增」中性色：候选全被冷却/去重/母题拒收，不是故障，W444） */
export const RUN_STATUS: Record<string, { label: string; bg: string; color: string; pulse?: boolean }> = {
  running: { label: '生成中', bg: 'rgba(var(--status-synth-bg),0.14)', color: 'rgb(var(--status-synth-fg))', pulse: true },
  success: { label: '已完成', bg: 'rgba(var(--status-success-bg),0.12)', color: 'rgb(var(--status-success-fg))' },
  failed: { label: '失败', bg: 'rgba(var(--status-error-bg),0.12)', color: 'rgb(var(--status-error-fg))' },
  skipped: { label: '无新增', bg: 'rgba(var(--status-muted-bg),0.14)', color: 'rgb(var(--status-muted-fg))' },
};

/** 运行阶段 → 中文（PS §5.3 阶段表） */
export const STAGE_LABEL: Record<string, string> = {
  collect: '采集', dedupe: '去重', score: '打分', distill: '提炼',
  persist: '入库', done: '完成', failed: '失败', skipped: '无新增',
};
export function stageLabel(s?: string | null): string {
  return s ? (STAGE_LABEL[s] ?? s) : '—';
}

/** 触发方式 → 中文（auto=自动 / manual=手动 / auto_catchup=补跑） */
export const TRIGGER_LABEL: Record<string, string> = {
  auto: '自动', manual: '手动', auto_catchup: '补跑',
};
export function triggerLabel(t?: string | null): string {
  return t ? (TRIGGER_LABEL[t] ?? t) : '—';
}

/** 受众 → 中文（male=男频 / female=女频，其余原样） */
export function audienceLabel(a?: string | null): string {
  if (a === 'male') return '男频';
  if (a === 'female') return '女频';
  return a || '—';
}

/**
 * 蓝海度 = 100 − 竞争度（PS §5.2：竞争度为反向指标，UI 全站统一以
 * 「蓝海度」正向展示，不直接展示 competition 原始分）。
 */
export function blueOcean(competition: number | null | undefined): number {
  const c = Number(competition);
  if (!Number.isFinite(c)) return 0;
  return Math.max(0, Math.min(100, Math.round(100 - c)));
}

/**
 * W386：搜索通道展示名。后端 `search_provider`：api 源为 searxng / magpie，其它为空串。
 * 未知非空值原样展示（不吞掉），空值返回空串。
 */
export function searchProviderLabel(provider?: string | null): string {
  const v = String(provider ?? '').trim();
  if (!v) return '';
  const low = v.toLowerCase();
  if (low === 'searxng') return 'SearXNG';
  if (low === 'magpie') return 'magpie';
  return v;
}

/**
 * W386：来源实际地址。api 源优先 `effective_url`（系统搜索通道实际检索地址），
 * 字段缺失（后端未部署 / 老数据）回退 `url`；两者都没有返回空串。
 */
export function sourceEffectiveUrl(s?: { effective_url?: unknown; url?: unknown } | null): string {
  const eff = typeof s?.effective_url === 'string' ? s.effective_url.trim() : '';
  if (eff) return eff;
  return typeof s?.url === 'string' ? s.url.trim() : '';
}

/**
 * W386：api 源 URL 输入框下方的提示。编辑用本条来源的 effective_url / provider；
 * 新增用列表里现有 api 源的通道信息；字段缺失时只给通用句，不编造地址。
 */
export function sourceEffectiveHint(
  effectiveUrl?: string | null,
  provider?: string | null,
): string {
  const url = String(effectiveUrl ?? '').trim();
  const prov = searchProviderLabel(provider);
  const head = '实际检索地址由系统搜索通道决定';
  const tail = '；此地址仅作记录';
  if (url && prov) return `${head}：${url}（当前 ${prov}）${tail}`;
  if (url) return `${head}：${url}${tail}`;
  if (prov) return `${head}（当前 ${prov}）${tail}`;
  return `${head}${tail}`;
}

/**
 * 来源类型 → 中文。
 * W386：api 源在类型后标出当前搜索通道（searxng → `搜索 API · SearXNG`，
 * magpie → `搜索 API · magpie`）；provider 缺失退回原 `搜索 API`。
 */
export function sourceTypeLabel(t?: string | null, provider?: string | null): string {
  if (t === 'rss') return 'RSS';
  if (t === 'html') return 'HTML 榜单';
  if (t === 'api') {
    const prov = searchProviderLabel(provider);
    return prov ? `搜索 API · ${prov}` : '搜索 API';
  }
  return t || '—';
}

/** 可信度 → 中文 + 语义色（high=ok / medium=warn / low=muted） */
export function credibilityMeta(c?: string | null): { label: string; tone: Tone } {
  if (c === 'high') return { label: '高可信', tone: 'ok' };
  if (c === 'medium') return { label: '中可信', tone: 'warn' };
  if (c === 'low') return { label: '低可信', tone: 'muted' };
  return { label: c || '—', tone: 'muted' };
}

/**
 * 解析灵感相关 hash 路由（page.tsx parseHash 的灵感分支，抽出便于单测）。
 * 返回 null 表示不是灵感路由。
 */
export function parseInspirationRoute(
  hash: string
): { name: 'inspiration-list' } | { name: 'inspiration-detail'; id: string } | null {
  const h = hash.replace(/^#/, '');
  if (h === '/inspiration' || h === '/inspiration/') return { name: 'inspiration-list' };
  const mInsp = h.match(/^\/inspiration\/([^/]+)$/);
  if (mInsp) return { name: 'inspiration-detail', id: decodeURIComponent(mInsp[1]) };
  // /drama 路由由 lib/drama.parseDramaRoute 接管（AI 漫剧模块）
  return null;
}

/* ---------- W278：顶栏灵感计数（stats 接口 + 降级 + 失败态） ---------- */

export interface InspirationCounts {
  total: number;
  /** 待评估 */
  fresh: number;
  /** 已采用 */
  adopted: number;
  /** 被合并的重复项数（只有 stats 接口给；列表降级时为 null） */
  duplicates: number | null;
  source: 'stats' | 'list';
}

/** 降级拉列表时的页大小：后端上限 100（原来写 500 会被 422，顶栏计数直接不显示） */
export const COUNTS_FALLBACK_PAGE_SIZE = 100;
/** stats 接口未上线时的控制台提示（测试也断言这句原文） */
export const COUNTS_FALLBACK_WARN = 'stats 接口未就绪，计数退化为前 100 条';
/** 计数失败时胶囊的 title：失败要看得见，不能让顶栏悄悄消失 */
export const COUNTS_FAILED_TITLE = '灵感计数加载失败，可刷新页面重试';
/** 同一份计数在导航之间至少复用这么久：30 秒内不重复打接口（事件触发时强制刷新） */
export const COUNTS_TTL_MS = 30_000;

/**
 * stats 接口是否尚未上线 → 调用方退回列表方式。
 * - 404 / 405：路由不存在 / 方法不对；
 * - 422 且错误体是 path/item_id 解析失败：stats 路由还没注册时，路径会落到 `/{item_id}`（int），
 *   FastAPI 返回的就是这种形状（生产实测如此，不是 404）。只认这一种 422，别把 stats 自己的校验错误也当未就绪。
 */
export function isStatsUnavailable(status: unknown, body?: any): boolean {
  const n = Number(status);
  if (n === 404 || n === 405) return true;
  if (n === 422 && Array.isArray(body?.detail)) {
    return body.detail.some((d: any) => Array.isArray(d?.loc) && d.loc[0] === 'path' && d.loc[1] === 'item_id');
  }
  return false;
}

function countNum(v: unknown): number {
  const n = Number(v);
  return Number.isFinite(n) ? n : 0;
}

/** GET /api/inspirations/stats → 顶栏计数 */
export function countsFromStats(
  s: { total?: unknown; pending?: unknown; adopted?: unknown; duplicate_count?: unknown } | null | undefined,
): InspirationCounts {
  return {
    total: countNum(s?.total),
    fresh: countNum(s?.pending),
    adopted: countNum(s?.adopted),
    duplicates: countNum(s?.duplicate_count),
    source: 'stats',
  };
}

/** 降级：列表响应 → 顶栏计数（只覆盖前 COUNTS_FALLBACK_PAGE_SIZE 条） */
export function countsFromList(
  d: { items?: any[]; total?: unknown } | null | undefined,
): InspirationCounts {
  const items = Array.isArray(d?.items) ? d!.items! : [];
  return {
    total: d?.total == null ? items.length : countNum(d.total),
    fresh: items.filter(it => it?.status === 'new').length,
    adopted: items.filter(it => it?.status === 'adopted').length,
    duplicates: null,
    source: 'list',
  };
}

export interface CountsCapsule { label: string; value: string; tone: 'brand' | 'cold' | 'ok' }

export interface CountsCapsuleOptions {
  /** 三个胶囊的标签：总数 / 中间 / 末尾。默认灵感那组 */
  labels?: [string, string, string];
  failedTitle?: string;
  loadingTitle?: string;
  /** title 末尾的补充说明；不传则按 source 生成（stats：重复项数；list：降级说明） */
  tail?: string;
}

/** 顶栏三个胶囊 + title：失败时三个都显示「—」并说明原因；没拿到时只显示总数位（与原行为一致） */
export function countsCapsules(
  counts: InspirationCounts | null,
  failed: boolean,
  opts: CountsCapsuleOptions = {},
): { chips: CountsCapsule[]; title: string } {
  const labels = opts.labels ?? ['灵感', '待评估', '已采用'];
  const failedTitle = opts.failedTitle ?? COUNTS_FAILED_TITLE;
  if (failed) {
    return {
      chips: [
        { label: labels[0], value: '—', tone: 'brand' },
        { label: labels[1], value: '—', tone: 'cold' },
        { label: labels[2], value: '—', tone: 'ok' },
      ],
      title: failedTitle,
    };
  }
  if (!counts) {
    return { chips: [{ label: labels[0], value: '00', tone: 'brand' }], title: opts.loadingTitle ?? '灵感计数加载中' };
  }
  const pad = (n: number) => String(n).padStart(2, '0');
  const tail = opts.tail ?? (counts.source === 'stats'
    ? ` · 被合并的重复项 ${counts.duplicates ?? 0}`
    : ` · 降级：按前 ${COUNTS_FALLBACK_PAGE_SIZE} 条统计`);
  // 没有数据时只显示总数，不显示 0 的细分胶囊（design-language §1.2）
  const sub: CountsCapsule[] = [
    { label: labels[1], value: pad(counts.fresh), tone: 'cold' },
    { label: labels[2], value: pad(counts.adopted), tone: 'ok' },
  ];
  const chips: CountsCapsule[] = [
    { label: labels[0], value: pad(counts.total), tone: 'brand' },
    ...(counts.total > 0 ? sub : []),
  ];
  return {
    chips,
    title: `${labels[0]} ${counts.total} · ${labels[1]} ${counts.fresh} · ${labels[2]} ${counts.adopted}${tail}`,
  };
}

/* ============================================================
   W452 / W454：内容质量规范的前端展示辅助
   - story_arc（终局目标 + 阶段目标 + 升级链）类型与归一化
   - payload 公开字段白名单（内部键不进正文）
   - 推断依据（内部）的中文标签拆分
   - 旧库 HTML 标签剥离（React 已转义，但旧文本仍会原样露出标签）
   ============================================================ */

export interface InspirationStoryArcStage {
  range?: string | null;
  goal?: string | null;
  opponent_move?: string | null;
  cost?: string | null;
  turn?: string | null;
}

export interface InspirationStoryArc {
  endgame_goal?: string | null;
  stakes?: string | null;
  stages?: InspirationStoryArcStage[] | null;
  escalation?: string | null;
  why_this_length?: string | null;
}

/** GET /api/inspirations/{id} 的响应新增字段；旧条目缺失或为 {} */
export interface InspirationStoryArcField {
  story_arc?: InspirationStoryArc | string | null;
}

export interface NormalizedStoryArcStage {
  range: string;
  goal: string;
  opponent_move: string;
  cost: string;
  turn: string;
}

export interface NormalizedStoryArc {
  endgame_goal: string;
  stakes: string;
  stages: NormalizedStoryArcStage[];
  escalation: string;
  why_this_length: string;
}

function trimmedText(v: unknown): string {
  if (v == null) return '';
  return typeof v === 'string' ? v.trim() : String(v).trim();
}

/**
 * story_arc 归一化：接受对象或 JSON 字符串；旧条目/坏数据返回全空结构。
 * 仅保留协议内字段，不把未知内部键带进展示层。
 */
export function normalizeStoryArc(raw: unknown): NormalizedStoryArc {
  let parsed: unknown = raw;
  if (typeof raw === 'string') {
    const text = raw.trim();
    if (!text) return normalizeStoryArc(null);
    try { parsed = JSON.parse(text); } catch { return normalizeStoryArc(null); }
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    return { endgame_goal: '', stakes: '', stages: [], escalation: '', why_this_length: '' };
  }
  const o = parsed as Record<string, unknown>;
  const rawStages = Array.isArray(o.stages) ? o.stages : [];
  const stages: NormalizedStoryArcStage[] = [];
  for (const item of rawStages) {
    if (!item || typeof item !== 'object' || Array.isArray(item)) continue;
    const s = item as Record<string, unknown>;
    const stage: NormalizedStoryArcStage = {
      range: trimmedText(s.range),
      goal: trimmedText(s.goal),
      opponent_move: trimmedText(s.opponent_move),
      cost: trimmedText(s.cost),
      turn: trimmedText(s.turn),
    };
    if (stage.range || stage.goal || stage.opponent_move || stage.cost || stage.turn) stages.push(stage);
  }
  return {
    endgame_goal: trimmedText(o.endgame_goal),
    stakes: trimmedText(o.stakes),
    stages,
    escalation: trimmedText(o.escalation),
    why_this_length: trimmedText(o.why_this_length),
  };
}

/** 任何协议内字段有内容才展示「长线目标」区块；旧条目 {} 不显示 */
export function storyArcHasContent(arc: NormalizedStoryArc | null | undefined): boolean {
  if (!arc) return false;
  return !!(arc.endgame_goal || arc.stakes || arc.escalation || arc.why_this_length || arc.stages.length);
}

/** `1-8` → `1–8 集`；已是「集」或非区间就原样/补「集」 */
export function storyArcRangeLabel(range: unknown): string {
  const s = trimmedText(range);
  if (!s) return '—';
  if (/[集章]$/.test(s)) return s;
  const m = s.match(/^(\d+)\s*[-–—~至]\s*(\d+)$/);
  if (m) return `${m[1]}–${m[2]} 集`;
  if (/^\d+$/.test(s)) return `${s} 集`;
  return s;
}

/** 剥离旧数据中残留的 HTML 标签（展示兜底，不解析实体、不渲染 HTML） */
export function stripHtmlTags(input: unknown): string {
  const raw = String(input ?? '');
  if (!raw) return '';
  return raw
    .replace(/<!--[\s\S]*?-->/g, '')
    .replace(/<\/?[a-zA-Z][^>]*?>/g, '');
}

/* -------------------- payload 白名单（仅公开字段） -------------------- */

export interface InspirationPayloadField {
  key: string;
  label: string;
}

/** 小说 payload 的公开字段白名单（W452 §3.2）；内部键（inference_notes/_qa/…）不在此列 */
export const NOVEL_PAYLOAD_PUBLIC_FIELDS: readonly InspirationPayloadField[] = [
  { key: 'audience', label: '受众' },
  { key: 'genre', label: '一级题材' },
  { key: 'subgenre', label: '细分题材' },
  { key: 'theme', label: '主题正文' },
  { key: 'notes', label: '补充意见' },
  { key: 'target_chapters', label: '目标章数' },
  { key: 'words_per_chapter', label: '每章字数' },
];

/** 漫剧 payload 的公开字段白名单（W452 §3.2） */
export const DRAMA_PAYLOAD_PUBLIC_FIELDS: readonly InspirationPayloadField[] = [
  { key: 'style', label: '视觉风格' },
  { key: 'episodes_target', label: '目标集数' },
  { key: 'duration_target_sec', label: '推荐单集时长' },
  { key: 'aspect_ratio', label: '推荐画幅' },
  { key: 'visual_refs', label: '视觉参考' },
];

export interface PayloadExtraRow {
  key: string;
  label: string;
  value: unknown;
}

/**
 * 只产出白名单内、且未在固定行展示的附加字段；未知键一律丢弃。
 * `shownKeys` 为上方已经显式渲染的字段，避免重复。
 */
export function payloadExtraRows(
  obj: Record<string, unknown> | null | undefined,
  fields: readonly InspirationPayloadField[],
  shownKeys: readonly string[] = [],
): PayloadExtraRow[] {
  if (!obj) return [];
  const shown = new Set(shownKeys);
  const rows: PayloadExtraRow[] = [];
  for (const field of fields) {
    if (shown.has(field.key)) continue;
    const value = obj[field.key];
    if (value == null || value === '') continue;
    rows.push({ key: field.key, label: field.label, value });
  }
  return rows;
}

/* -------------------- 推断依据（内部） -------------------- */

export interface InferenceNoteRow {
  label: string;
  text: string;
}

const INFERENCE_TEXT_REPLACEMENTS: Array<[RegExp, string]> = [
  [/\bwords_per_chapter\b/gi, '每章字数'],
  [/\btarget_chapters\b/gi, '目标章数'],
  [/\bduration_target_sec\b/gi, '单集时长'],
  [/\bepisodes_target\b/gi, '目标集数'],
  [/\bwhy_this_length\b/gi, '篇幅依据'],
  [/\bgenre_major\b/gi, '一级题材'],
  [/\bgenre_minor\b/gi, '细分题材'],
  [/\bgenre_l1\b/gi, '一级题材'],
  [/\bgenre_l2\b/gi, '细分题材'],
  [/\bstory_arc\b/gi, '长线目标'],
  [/\binference_notes\b/gi, '推断依据'],
  [/\bvisual_refs\b/gi, '视觉参考'],
  [/\bscores\b/gi, '评分'],
  [/\bheat\b/gi, '热度'],
  [/\bcompetition\b/gi, '竞争度'],
  [/\bgap\b/gi, '供给缺口'],
  [/\bfeasibility\b/gi, '可执行性'],
  [/\btotal\b/gi, '综合推荐分'],
  [/\bround\(/gi, '四舍五入('],
  [/\brhythm\b/gi, '节奏'],
  [/\bstyle\b/gi, '视觉风格'],
  [/\btop\s*20\b/gi, '前 20 名'],
  [/\bnovel\b/gi, '小说'],
  [/\bdrama\b/gi, '漫剧'],
];

/** 推断依据正文里的英文键名/术语转成中文；不改动数字与统计口径 */
export function humanizeInferenceText(raw: unknown): string {
  let s = trimmedText(raw);
  for (const [re, label] of INFERENCE_TEXT_REPLACEMENTS) s = s.replace(re, label);
  return s;
}

const INFERENCE_LABEL_MAP: Record<string, string> = {
  episodes_target: '目标集数',
  duration_target_sec: '单集时长',
  style: '视觉风格',
  aspect_ratio: '画幅',
  target_chapters: '目标章数',
  words_per_chapter: '每章字数',
  'novel target_chapters/words_per_chapter': '小说章数与单章字数',
  'novel 章数/单章': '小说章数与单章字数',
  novel_payload: '小说章数与单章字数',
  'genre_major/genre_minor': '题材对应',
  genre_major: '一级题材',
  genre_minor: '细分题材',
  'scores 依据': '评分依据',
  why_this_length: '篇幅依据',
  story_arc: '长线目标',
  inference_notes: '推断依据',
  visual_refs: '视觉参考',
  rhythm: '节奏',
};

function inferenceLabelFor(rawLabel: string): string {
  const key = rawLabel.trim();
  if (!key) return '推断说明';
  const mapped = INFERENCE_LABEL_MAP[key] ?? INFERENCE_LABEL_MAP[key.toLowerCase()];
  if (mapped) return mapped;
  if (/target_chapters|words_per_chapter/i.test(key)) return '小说章数与单章字数';
  if (/episodes_target/i.test(key)) return '目标集数';
  if (/duration_target_sec/i.test(key)) return '单集时长';
  if (/genre_major|genre_minor|题材/i.test(key)) return '题材对应';
  if (/novel_payload/i.test(key)) return '小说章数与单章字数';
  if (/scores/i.test(key)) return '评分依据';
  if (/aspect_ratio/i.test(key)) return '画幅';
  if (/inference_notes/i.test(key)) return '推断依据';
  const humanized = humanizeInferenceText(key);
  if (/[A-Za-z]/.test(humanized) && !/[\u4e00-\u9fff]/.test(humanized)) return '推断说明';
  return humanized || '推断说明';
}

/** 从两处 payload 读取推断依据：优先漫剧，其次小说，去重 */
export function collectInferenceNotes(
  payloads: Array<Record<string, unknown> | null | undefined> | Record<string, unknown> | null | undefined,
): string {
  const list = Array.isArray(payloads) ? payloads : [payloads];
  const out: string[] = [];
  for (const p of list) {
    const note = trimmedText(p && typeof p === 'object' ? (p as Record<string, unknown>).inference_notes : '');
    if (note && !out.includes(note)) out.push(note);
  }
  return out.join('\n\n');
}

/**
 * 把 inference_notes 拆成「中文标签 + 依据正文」行。
 * 兼容「episodes_target：…」这类前缀，也保留原本就是中文的行标签；
 * 内容里的英文键名同步转中文，避免把技术键裸露给运营。
 */
export function parseInferenceNotes(raw: unknown): InferenceNoteRow[] {
  const text = trimmedText(raw);
  if (!text) return [];
  const rows: Array<{ label: string; parts: string[] }> = [];
  let current: { label: string; parts: string[] } | null = null;
  for (const line of text.split(/\r?\n/)) {
    const t = line.trim();
    if (!t) continue;
    const m = /^([^：:]{1,48})[：:]\s*(.*)$/.exec(t);
    if (m) {
      if (current) rows.push(current);
      // 真实数据既有「episodes_target：…」也有「episodes_target=48：…」，
      // 后者要把 48 保留下来，不能把整个 key=value 当标签丢掉数值。
      let rawLabel = m[1].trim();
      let prefixValue = '';
      const eq = /^([A-Za-z_][\w /]*?)\s*=\s*(.+)$/.exec(rawLabel);
      if (eq) {
        rawLabel = eq[1].trim();
        prefixValue = eq[2].trim();
      }
      let label = inferenceLabelFor(rawLabel);
      let body = humanizeInferenceText(m[2] ?? '');
      if (prefixValue) {
        const value = humanizeInferenceText(prefixValue);
        if (value.length <= 20) label = `${label}（${value}）`;
        else body = `${value}：${body}`;
      }
      current = {
        label,
        parts: [body],
      };
    } else if (current) {
      current.parts.push(humanizeInferenceText(t));
    } else {
      current = { label: '推断说明', parts: [humanizeInferenceText(t)] };
    }
  }
  if (current) rows.push(current);
  return rows
    .map(r => ({ label: r.label, text: r.parts.filter(Boolean).join('\n').trim() }))
    .filter(r => r.label || r.text);
}
