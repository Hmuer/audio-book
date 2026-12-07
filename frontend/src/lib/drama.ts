// AI 漫剧（drama）的纯展示逻辑：状态/步骤映射、进度推导、错误语义解析。
// 供 DramaPage / DramaWorkbenchPage / CreateDramaDialog 复用；
// tests/drama-status.test.mjs 内联同一份映射做回归（与 inspiration 模块同做法）。
import type { DramaEpisode, DramaStage } from './api';

export type Tone = 'cold' | 'ok' | 'warn' | 'muted' | 'bad' | 'synth';

/** tone → chip 的背景/前景（全部来自 CSS token，禁止 hex） */
export function toneChipStyle(tone: Tone): { background: string; color: string } {
  if (tone === 'cold') return { background: 'rgba(var(--status-info-bg),0.12)', color: 'rgb(var(--status-info-fg))' };
  if (tone === 'ok') return { background: 'rgba(var(--status-success-bg),0.12)', color: 'rgb(var(--status-success-fg))' };
  if (tone === 'warn') return { background: 'rgba(var(--status-warn-bg),0.14)', color: 'rgb(var(--status-warn-fg))' };
  if (tone === 'bad') return { background: 'rgba(var(--status-error-bg),0.12)', color: 'rgb(var(--status-error-fg))' };
  if (tone === 'synth') return { background: 'rgba(var(--status-synth-bg),0.14)', color: 'rgb(var(--status-synth-fg))' };
  return { background: 'rgba(var(--status-muted-bg),0.12)', color: 'rgb(var(--status-muted-fg))' };
}

/** 项目状态（§14.1）：draft / in_production / ready / exported / blocked */
export const PROJECT_STATUS: Record<string, { label: string; tone: Tone }> = {
  draft: { label: '草稿', tone: 'muted' },
  in_production: { label: '制作中', tone: 'cold' },
  ready: { label: '已合成', tone: 'ok' },
  exported: { label: '已导出', tone: 'ok' },
  blocked: { label: '预算熔断', tone: 'warn' },
};
export function projectStatusMeta(s?: string | null): { label: string; tone: Tone } {
  return PROJECT_STATUS[String(s || '')] ?? { label: s || '—', tone: 'muted' };
}

/** 集状态（§14.1，9 值） */
export const EPISODE_STATUS: Record<string, { label: string; tone: Tone }> = {
  draft: { label: '未开始', tone: 'muted' },
  scripted: { label: '已出剧本', tone: 'cold' },
  assets_ready: { label: '设定完成', tone: 'cold' },
  shots_ready: { label: '分镜图完成', tone: 'cold' },
  voiced: { label: '已配音', tone: 'cold' },
  video_ready: { label: '视频就绪', tone: 'ok' },
  composed: { label: '已合成', tone: 'ok' },
  exported: { label: '已导出', tone: 'ok' },
  failed: { label: '失败', tone: 'bad' },
};
export function episodeStatusMeta(s?: string | null): { label: string; tone: Tone } {
  return EPISODE_STATUS[String(s || '')] ?? { label: s || '—', tone: 'muted' };
}

/** 视频子状态（§14.1）：pending_model / partial / ready / skipped */
export const VIDEO_STATUS: Record<string, { label: string; tone: Tone }> = {
  pending_model: { label: '待视频', tone: 'warn' },
  partial: { label: '部分视频', tone: 'warn' },
  ready: { label: '视频就绪', tone: 'ok' },
  skipped: { label: '已跳过视频', tone: 'muted' },
};
export function videoStatusMeta(s?: string | null): { label: string; tone: Tone } {
  return VIDEO_STATUS[String(s || '')] ?? { label: s || '—', tone: 'muted' };
}

/** 镜产物状态：pending / ready / failed / stale */
export function shotStatusMeta(s?: string | null): { label: string; tone: Tone } {
  if (s === 'ready') return { label: '已生成', tone: 'ok' };
  if (s === 'failed') return { label: '失败', tone: 'bad' };
  if (s === 'stale') return { label: '待重生成', tone: 'warn' };
  if (s === 'skipped') return { label: '已跳过', tone: 'muted' };
  if (s === 'submitted' || s === 'rendering') return { label: '生成中', tone: 'synth' };
  return { label: '未生成', tone: 'muted' };
}

/** 任务状态：queued / running / success / failed / cancelled / blocked */
export function taskStatusMeta(s?: string | null): { label: string; tone: Tone } {
  if (s === 'success') return { label: '已完成', tone: 'ok' };
  if (s === 'failed') return { label: '失败', tone: 'bad' };
  if (s === 'queued') return { label: '排队中', tone: 'cold' };
  if (s === 'running') return { label: '运行中', tone: 'synth' };
  if (s === 'cancelled') return { label: '已取消', tone: 'muted' };
  if (s === 'blocked') return { label: '预算熔断', tone: 'warn' };
  return { label: s || '—', tone: 'muted' };
}

/** 六个阶段（§5.3）：步骤条与阶段 Tab 同源 */
export const STEPS: { stage: DramaStage; label: string; tab: string }[] = [
  { stage: 'script', label: '剧本分镜', tab: '剧本' },
  { stage: 'assets', label: '角色场景', tab: '设定' },
  { stage: 'shots', label: '分镜图', tab: '分镜' },
  { stage: 'tts', label: '配音', tab: '配音' },
  { stage: 'video', label: '视频', tab: '视频' },
  { stage: 'compose', label: '合成导出', tab: '成片' },
];

export const STAGE_LABEL: Record<string, string> = {
  script: '剧本分镜', assets: '角色场景', shots: '分镜图',
  tts: '配音', video: '视频', compose: '合成导出',
};
export function stageLabel(s?: string | null): string {
  return s ? (STAGE_LABEL[s] ?? s) : '—';
}

/**
 * 集状态 → 已完成到第几个阶段（1..6，0=未开始）。
 * 用于步骤条：≤ 该值的步骤为「完成」，下一段为「当前」。
 */
export function stageReachedIndex(status?: string | null): number {
  switch (status) {
    case 'draft': return 0;
    case 'scripted': return 1;
    case 'assets_ready': return 2;
    case 'shots_ready': return 3;
    case 'voiced': return 4;
    case 'video_ready': return 5;
    case 'composed':
    case 'exported': return 6;
    case 'failed': return 0;
    default: return 0;
  }
}

/** 阶段 → 该阶段完成后集应进入的状态（用于前端预判下一个可执行阶段） */
export const STAGE_DONE_STATUS: Record<DramaStage, string> = {
  script: 'scripted',
  assets: 'assets_ready',
  shots: 'shots_ready',
  tts: 'voiced',
  video: 'video_ready',
  compose: 'composed',
};

/** 各阶段的前置集状态（与后端 _STAGE_DEP 对齐） */
const STAGE_PREV_STATUS: Record<DramaStage, string> = {
  script: 'draft',
  assets: 'scripted',
  shots: 'assets_ready',
  tts: 'shots_ready',
  video: 'voiced',
  compose: 'voiced',
};

/**
 * 阶段前置条件（与后端 _STAGE_DEP 对齐）：
 * script←draft；assets←scripted；shots←assets_ready；tts←shots_ready；
 * video←voiced（且需激活视频模型）；compose←voiced 或 video_ready。
 */
export function canRunStage(stage: DramaStage, ep: { status?: string | null } | null | undefined): boolean {
  if (!ep) return false;
  const st = String(ep.status || '');
  if (stage === 'video') return st === 'voiced';
  if (stage === 'compose') return st === 'voiced' || st === 'video_ready';
  return st === STAGE_PREV_STATUS[stage];
}

/** 项目级进度 = 已完成集数 ÷ 目标集数（单调，不倒退） */
export function projectProgressPct(done: number | null | undefined, target: number | null | undefined): number {
  const t = Number(target);
  if (!Number.isFinite(t) || t <= 0) return 0;
  const d = Number(done);
  if (!Number.isFinite(d)) return 0;
  return Math.max(0, Math.min(100, Math.round(d * 100 / t)));
}

/** 分镜就绪率（≥90% 视为达标，§5.3.3） */
export function shotsReadyRatio(shots: { image_status?: string }[] | null | undefined): {
  ready: number; total: number; pct: number; ok: boolean; failed: number;
} {
  const list = Array.isArray(shots) ? shots : [];
  const total = list.length;
  const ready = list.filter(s => s.image_status === 'ready').length;
  const failed = list.filter(s => s.image_status === 'failed').length;
  const pct = total ? Math.round(ready * 100 / total) : 0;
  return { ready, total, pct, ok: total > 0 && pct >= 90 && failed === 0, failed };
}

export function fmtMoney(v: number | null | undefined): string {
  const n = Number(v);
  if (!Number.isFinite(n)) return '¥0';
  return `¥${n.toFixed(n < 1 ? 3 : 2)}`;
}

/** 预算是否已用尽（§8.5：spent >= budget 即熔断） */
export function isBudgetExhausted(spent: number | null | undefined, budget: number | null | undefined): boolean {
  const s = Number(spent);
  const b = Number(budget);
  if (!Number.isFinite(s) || !Number.isFinite(b)) return false;
  return b > 0 && s >= b;
}

/**
 * 从 axios/fetch 错误里解析 HTTP 状态与可读 detail。
 * api.ts 的 _fetch 会把 status / detail 挂到 Error 上；其它错误退化为 0 + message。
 */
export function dramaErrInfo(e: unknown): { status: number; detail: string } {
  const err = e as any;
  const status = Number(err?.status) || 0;
  const raw = String(err?.detail || err?.message || e || '未知错误');
  return { status, detail: raw.replace(/^HTTP \d+:\s*/, '') };
}

/** 409 的中文语义化说明（乐观锁 / 未配置视频模型 / 阶段已在运行） */
export function explainConflict(detail: string): string {
  const d = String(detail || '');
  if (d.includes('分镜表已被修改')) return '分镜表已在别处被修改，已为你刷新最新版本，请重新编辑后保存。';
  if (d.includes('未配置视频模型')) return '尚未配置并激活视频模型，可在「系统 → 设置」的模型配置中激活。';
  if (d.includes('已有任务在运行')) return '本集该阶段已有任务在运行，请等待完成后再试。';
  if (d.includes('预算')) return d;
  return d || '操作冲突，请刷新后重试。';
}

/**
 * 解析漫剧相关 hash 路由（page.tsx parseHash 的 drama 分支，抽出便于单测）。
 * 返回 null 表示不是漫剧路由。
 */
export function parseDramaRoute(
  hash: string
): { name: 'drama-list' } | { name: 'drama-workbench'; id: string } | null {
  const h = hash.replace(/^#/, '');
  if (h === '/drama' || h === '/drama/') return { name: 'drama-list' };
  const m = h.match(/^\/drama\/([^/]+)$/);
  if (m) return { name: 'drama-workbench', id: decodeURIComponent(m[1]) };
  return null;
}
