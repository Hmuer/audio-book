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

/** 运行状态 → 文案 + 语义色（running=synth、success=success、failed=error） */
export const RUN_STATUS: Record<string, { label: string; bg: string; color: string; pulse?: boolean }> = {
  running: { label: '生成中', bg: 'rgba(var(--status-synth-bg),0.14)', color: 'rgb(var(--status-synth-fg))', pulse: true },
  success: { label: '已完成', bg: 'rgba(var(--status-success-bg),0.12)', color: 'rgb(var(--status-success-fg))' },
  failed: { label: '失败', bg: 'rgba(var(--status-error-bg),0.12)', color: 'rgb(var(--status-error-fg))' },
};

/** 运行阶段 → 中文（PS §5.3 阶段表） */
export const STAGE_LABEL: Record<string, string> = {
  collect: '采集', dedupe: '去重', score: '打分', distill: '提炼',
  persist: '入库', done: '完成', failed: '失败',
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

/** 来源类型 → 中文 */
export function sourceTypeLabel(t?: string | null): string {
  if (t === 'rss') return 'RSS';
  if (t === 'html') return 'HTML 榜单';
  if (t === 'api') return '搜索 API';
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
): { name: 'inspiration-list' } | { name: 'inspiration-detail'; id: string } | { name: 'drama-detail'; id: string } | null {
  const h = hash.replace(/^#/, '');
  if (h === '/inspiration' || h === '/inspiration/') return { name: 'inspiration-list' };
  const mInsp = h.match(/^\/inspiration\/([^/]+)$/);
  if (mInsp) return { name: 'inspiration-detail', id: decodeURIComponent(mInsp[1]) };
  const mDrama = h.match(/^\/drama\/([^/]+)$/);
  if (mDrama) return { name: 'drama-detail', id: decodeURIComponent(mDrama[1]) };
  return null;
}
