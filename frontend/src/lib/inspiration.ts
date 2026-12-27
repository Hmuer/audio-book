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
