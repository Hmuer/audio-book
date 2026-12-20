// AI 漫剧（drama）的纯展示逻辑：状态/步骤映射、进度推导、错误语义解析。
// 供 DramaPage / DramaWorkbenchPage / CreateDramaDialog 复用；
// tests/drama-status.test.mjs 内联同一份映射做回归（与 inspiration 模块同做法）。
import type { DramaEpisode, DramaStage } from './api';

export type Tone = 'cold' | 'ok' | 'warn' | 'muted' | 'bad' | 'synth' | 'neutral' | 'idle';

/** tone → chip 的背景/前景（全部来自 CSS token，禁止 hex）；ring 只给需要描边的 tone */
export function toneChipStyle(tone: Tone): { background: string; color: string; ring?: string } {
  if (tone === 'cold') return { background: 'rgba(var(--status-info-bg),0.12)', color: 'rgb(var(--status-info-fg))' };
  if (tone === 'ok') return { background: 'rgba(var(--status-success-bg),0.12)', color: 'rgb(var(--status-success-fg))' };
  if (tone === 'warn') return { background: 'rgba(var(--status-warn-bg),0.14)', color: 'rgb(var(--status-warn-fg))' };
  if (tone === 'bad') return { background: 'rgba(var(--status-error-bg),0.12)', color: 'rgb(var(--status-error-fg))' };
  if (tone === 'synth') return { background: 'rgba(var(--status-synth-bg),0.14)', color: 'rgb(var(--status-synth-fg))' };
  // R13：中性灰蓝（passed 用）——不能给「安全」的绿色；与 muted / idle 都不同
  // R16：底色从 ink-400@0.35 提到 ink-600@0.22 —— 「未检查」改成无底色后，在卡片底上两者 ΔE 只有 6.9（< 8），
  // 提亮后页面底 / 卡片底 / 悬停行上 ΔE 分别为 14.8 / 12.3 / 11.8（tests/drama-originality.test.mjs 里有断言）。
  if (tone === 'neutral') return { background: 'rgba(var(--ink-600),0.22)', color: 'rgb(var(--ink-700))' };
  // R16：「未检查」= 描边、无底色 + 亮一档灰字。原 ink-500 灰字在页面底上只有 3.49:1（低于 AA 4.5:1），
  // 改成 ink-600；底色改透明，用 1px 内描边（同样 ink-600，悬停行上非文本对比度 ≥ 3:1）和「未完成检查」的灰底区分（内描边不改尺寸，五种徽标高度一致）。
  if (tone === 'idle') return { background: 'transparent', color: 'rgb(var(--ink-600))', ring: 'inset 0 0 0 1px rgb(var(--ink-600))' };
  return { background: 'rgba(var(--status-muted-bg),0.12)', color: 'rgb(var(--status-muted-fg))' };
}

/**
 * R16：原创徽标的内联样式（列表页 / 详情页共用同一份，唯一映射）。
 * 只有「未检查」带描边：boxShadow 用内描边，不占布局尺寸。
 */
export function originalityChipStyle(status: string): { background: string; color: string; boxShadow?: string } {
  const s = toneChipStyle(originalityMeta(status).tone as Tone);
  return s.ring ? { background: s.background, color: s.color, boxShadow: s.ring } : { background: s.background, color: s.color };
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
  // W305：质检三态里的 incomplete 会经 status 字段透出；没这条会直接显示英文 `incomplete`
  incomplete: { label: '未完成（缺件）', tone: 'warn' },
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

/**
 * 镜级视频「已生成」的状态集合（与后端 `READY_VIDEO_STATUSES` 对齐）。
 * `dialogue_warn` 是台词覆盖率 0.45–0.7 的护栏档：视频已生成、可正常出片与合成，
 * 只是台词可能存在识别误差，需要一眼看到但**不能当失败拦掉**。
 */
export const VIDEO_READY_STATUSES = ['ready', 'dialogue_warn'] as const;

/** 镜级视频是否已生成（进度计数 / 可用性判断统一走这里，避免各处漏判 dialogue_warn） */
export function isShotVideoReady(s?: string | null): boolean {
  return VIDEO_READY_STATUSES.includes(String(s || '') as typeof VIDEO_READY_STATUSES[number]);
}

/**
 * 镜产物状态：pending / ready / dialogue_warn / dialogue_failed / failed / stale / skipped / submitted / rendering
 * `title` 供 Chip 的 tooltip 使用。
 *
 * 三档台词相关状态必须互异（后端 W110 两档护栏）：
 *   ready           绿 · 已生成
 *   dialogue_warn   警告色 · 已生成（台词告警）· 算已生成，照常出片
 *   dialogue_failed 红 · 已生成（台词未通过）· 不算已生成，但**有视频**，
 *                   需手动重跑该镜而非整集重跑（整集重跑会二次花钱）
 */
export function shotStatusMeta(s?: string | null): { label: string; tone: Tone; title?: string } {
  if (s === 'ready') return { label: '已生成', tone: 'ok' };
  if (s === 'dialogue_warn') {
    return {
      label: '已生成（台词告警）',
      tone: 'warn',
      title: '台词覆盖率偏低，可能是识别误差；已正常出片与合成',
    };
  }
  if (s === 'dialogue_failed') {
    return {
      label: '已生成（台词未通过）',
      tone: 'bad',
      title: '视频已生成但台词覆盖过低，需手动重跑该镜，不要整集重跑',
    };
  }
  if (s === 'failed') return { label: '失败', tone: 'bad' };
  if (s === 'stale') return { label: '待重生成', tone: 'warn' };
  if (s === 'skipped') return { label: '已跳过', tone: 'muted' };
  if (s === 'submitted' || s === 'rendering') return { label: '生成中', tone: 'synth' };
  return { label: '未生成', tone: 'muted' };
}

/**
 * 镜级视频「已生成但台词未通过」：视频文件在、只是台词闸门判定不合格。
 * 不计入进度（与后端 failed 档一致），但界面上不能与「空镜 / 未生成」混为一谈。
 */
export function isShotDialogueFailed(s?: string | null): boolean {
  return String(s || '') === 'dialogue_failed';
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

/** 七个阶段（§5.3 v1.1）：步骤条与阶段 Tab 同源；outline 为项目级，其余按集 */
export const STEPS: { stage: DramaStage; label: string; tab: string }[] = [
  { stage: 'outline', label: '大纲设定', tab: '大纲' },
  { stage: 'script', label: '剧本分镜', tab: '剧本' },
  { stage: 'assets', label: '角色场景', tab: '设定' },
  { stage: 'shots', label: '分镜图', tab: '分镜' },
  { stage: 'tts', label: '配音', tab: '配音' },
  { stage: 'video', label: '视频', tab: '视频' },
  { stage: 'compose', label: '合成导出', tab: '成片' },
];

export const STAGE_LABEL: Record<string, string> = {
  outline: '大纲设定', script: '剧本分镜', assets: '角色场景', shots: '分镜图',
  tts: '配音', video: '视频', compose: '合成导出',
};
export function stageLabel(s?: string | null): string {
  return s ? (STAGE_LABEL[s] ?? s) : '—';
}

/**
 * 阶段 → 「动作按钮」文案（动词开头，§3.2）。
 * 必须覆盖全部 7 个阶段：缺项时兜底为「提交{阶段名}」，绝不能落到某个具体阶段的文案
 * （历史上移动端吸底按钮用三元链，outline 落进 else 显示成「合成」，与实际行为不符）。
 */
export const STAGE_ACTION_LABEL: Record<DramaStage, string> = {
  outline: '生成大纲',
  script: '生成剧本',
  assets: '生成设定',
  shots: '生成分镜图',
  tts: '生成配音',
  video: '生成视频',
  compose: '合成',
};

export function stageActionLabel(stage: DramaStage | string | null | undefined): string {
  if (!stage) return '提交';
  const hit = STAGE_ACTION_LABEL[stage as DramaStage];
  if (hit) return hit;
  // 未知阶段：给出明确文案而不是误导成「合成」
  return `提交${stageLabel(stage)}`;
}

/** 项目级阶段（无 episode_id）：提交时不带集号 */
export function isProjectStage(stage: DramaStage): boolean {
  return stage === 'outline';
}

/**
 * 已完成到第几个步骤（0..7），用于步骤条：≤ 该值的步骤为「完成」，下一段为「当前」。
 * outline 是项目级：hasOutline=false 时其余步骤一律未完成（后端 script 会 422）。
 */
export function stageReachedIndex(status?: string | null, hasOutline = true): number {
  if (!hasOutline) return 0;
  switch (status) {
    case 'draft': return 1;        // 仅 outline 完成
    case 'scripted': return 2;
    case 'assets_ready': return 3;
    case 'shots_ready': return 4;
    case 'voiced': return 5;
    case 'video_ready': return 6;
    case 'composed':
    case 'exported': return 7;
    case 'failed': return 1;
    default: return 1;
  }
}

/** 阶段 → 该阶段完成后集应进入的状态（outline 为项目级，不改集状态） */
export const STAGE_DONE_STATUS: Record<DramaStage, string> = {
  outline: 'draft',
  script: 'scripted',
  assets: 'assets_ready',
  shots: 'shots_ready',
  tts: 'voiced',
  video: 'video_ready',
  compose: 'composed',
};

/** 各阶段的前置集状态（与后端 _check_stage_dep 对齐） */
const STAGE_PREV_STATUS: Record<DramaStage, string> = {
  outline: 'draft',
  script: 'draft',
  assets: 'scripted',
  shots: 'assets_ready',
  tts: 'shots_ready',
  video: 'voiced',
  compose: 'voiced',
};

/**
 * W353：集级 `failed` 是「可恢复失败态」。
 * W352 后端口径：只放行**失败的那个阶段**本身，其它阶段要求先重跑失败阶段；
 * 找不到失败阶段记录时（批量文本失败不带 episode_id）退回「重跑剧本」。
 * 这里只做兜底默认值，真实失败阶段由页面从任务记录 / 错误原文解析后传入。
 */
export const FAILED_RERUN_STAGES: DramaStage[] = ['script'];

/** 阶段前置的「缺什么」（给禁用按钮的 tooltip 用，不能再说笼统的「前置阶段未完成」） */
export const STAGE_REQUIRES_LABEL: Record<DramaStage, string> = {
  outline: '',
  script: '大纲设定',
  assets: '剧本',
  shots: '角色场景设定',
  tts: '分镜图',
  video: '配音',
  compose: '视频',
};

/**
 * 阶段前置条件（与后端 _check_stage_dep 对齐）：
 * outline 为项目级（不依赖集）；script 需已有 outline 且集为 draft；
 * assets←scripted；shots←assets_ready；tts←shots_ready；
 * video←voiced（且需激活视频模型）；compose←voiced 或 video_ready。
 */
export function canRunStage(
  stage: DramaStage,
  ep: { status?: string | null } | null | undefined,
  hasOutline = true,
  failedStage?: DramaStage | string | null,
): boolean {
  if (stage === 'outline') return true; // 项目级：是否需 force 由 UI/后端闸门判断
  if (!hasOutline) return false;        // 未生成大纲：script 及其后全部不可执行
  if (!ep) return false;
  const st = String(ep.status || '');
  // W353：失败集只放行失败阶段本身；判定不到失败阶段时按后端兜底「重跑剧本」
  if (st === 'failed') {
    const retry = String(failedStage || '');
    return retry ? retry === stage : FAILED_RERUN_STAGES.includes(stage);
  }
  if (stage === 'video') return st === 'voiced';
  if (stage === 'compose') return st === 'voiced' || st === 'video_ready';
  return st === STAGE_PREV_STATUS[stage];
}

/** 字段来源标注（§8.1.8 `_sources`）：user=用户指定 / agent=Agent 判断 */
export function sourceLabel(v?: string | null): { label: string; tone: Tone } {
  if (v === 'user') return { label: '用户指定', tone: 'cold' };
  return { label: 'Agent 判断', tone: 'muted' };
}

/** 资产字段是否已被用户编辑锁定（`profile_json._locked_by_user`） */
export function isFieldLocked(profile: Record<string, any> | null | undefined, field: string): boolean {
  const locked = profile?._locked_by_user;
  return Array.isArray(locked) && locked.map(String).includes(field);
}

/** 资产 kind → 中文 */
export function assetKindLabel(kind?: string | null): string {
  if (kind === 'character') return '角色';
  if (kind === 'scene') return '场景';
  if (kind === 'prop') return '道具';
  return kind || '—';
}

/** role_type / scene_type / prop_type 枚举中文 */
export function roleTypeLabel(kind: string | null | undefined, v?: string | null): string {
  if (!v) return '—';
  if (kind === 'character') {
    return ({ protagonist: '主角', antagonist: '对手', supporting: '配角', functional: '功能性' } as Record<string, string>)[v] || v;
  }
  if (kind === 'scene') {
    return ({ interior: '内景', exterior: '外景' } as Record<string, string>)[v] || v;
  }
  if (kind === 'prop') {
    return ({ key: '关键道具', ambience: '氛围道具' } as Record<string, string>)[v] || v;
  }
  return v;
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
export function dramaErrInfo(e: unknown): { status: number; detail: string; code: string } {
  const err = e as any;
  const status = Number(err?.status) || 0;
  const raw = String(err?.detail || err?.message || e || '未知错误');
  // W326：错误码优先判断（后端错误体 detail.code），文案只做兜底
  return { status, detail: raw.replace(/^HTTP \d+:\s*/, ''), code: String(err?.code || '') };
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
 *
 * 支持的形态（阶段 1）：
 *   #/drama
 *   #/drama/:id
 *   #/drama/:id/vol/:vol/ep/:idx            定位到某卷某集（刷新可回位）
 *   #/drama/:id/vol/:vol/ep/:idx/:stage     再定位到集内阶段 Tab
 *   #/drama/:id/global/:tab                 全局工作区某个 Tab
 */
export type DramaRoute =
  | { name: 'drama-list' }
  | {
      name: 'drama-workbench';
      id: string;
      vol?: number;
      ep?: number;
      stage?: string;
      globalTab?: string;
    };

export function parseDramaRoute(hash: string): DramaRoute | null {
  const h = hash.replace(/^#/, '').replace(/\/+$/, '');
  if (h === '/drama' || h === '') return { name: 'drama-list' };

  const mBase = h.match(/^\/drama\/([^/]+)$/);
  if (mBase) return { name: 'drama-workbench', id: decodeURIComponent(mBase[1]) };

  const mGlobal = h.match(/^\/drama\/([^/]+)\/global\/([^/]+)$/);
  if (mGlobal) {
    return { name: 'drama-workbench', id: decodeURIComponent(mGlobal[1]), globalTab: decodeURIComponent(mGlobal[2]) };
  }

  // W344：新深链接 #/drama/:id/ep/:idx（不带卷号）；旧 /vol/x/ep/y 继续可用
  const mEpShort = h.match(/^\/drama\/([^/]+)\/ep\/(\d+)(?:\/([^/]+))?$/);
  if (mEpShort) {
    const ep = Number(mEpShort[2]);
    if (!Number.isFinite(ep) || ep < 1) return null;
    return {
      name: 'drama-workbench',
      id: decodeURIComponent(mEpShort[1]),
      ep,
      ...(mEpShort[3] ? { stage: decodeURIComponent(mEpShort[3]) } : {}),
    };
  }

  const mEp = h.match(/^\/drama\/([^/]+)\/vol\/(\d+)\/ep\/(\d+)(?:\/([^/]+))?$/);
  if (mEp) {
    const vol = Number(mEp[2]);
    const ep = Number(mEp[3]);
    if (!Number.isFinite(vol) || vol < 1 || !Number.isFinite(ep) || ep < 1) return null;
    return {
      name: 'drama-workbench',
      id: decodeURIComponent(mEp[1]),
      vol,
      ep,
      ...(mEp[4] ? { stage: decodeURIComponent(mEp[4]) } : {}),
    };
  }
  return null;
}

/** 拼工作台 hash（切卷/集/阶段时写回地址栏，刷新可回位） */
export function buildWorkbenchHash(
  id: string,
  pos?: { vol?: number; ep?: number; stage?: string; globalTab?: string },
): string {
  const base = `#/drama/${encodeURIComponent(id)}`;
  if (!pos) return base;
  if (pos.globalTab) return `${base}/global/${encodeURIComponent(pos.globalTab)}`;
  // W344：集内定位统一用短式 /ep/:idx（卷号不再是必需）；卷号只用于列表内部分组
  if (pos.ep) {
    return `${base}/ep/${pos.ep}${pos.stage ? `/${encodeURIComponent(pos.stage)}` : ''}`;
  }
  return base;
}

/* ============================ 双工作区（阶段 1） ============================ */

/** 顶层工作区：全局（项目级）与单集制作 */
export const WORKSPACES = [
  { key: 'global', label: '全局工作区' },
  { key: 'episode', label: '单集制作' },
] as const;
export type WorkspaceKey = typeof WORKSPACES[number]['key'];

/** 全局工作区 Tab（项目级） */
export const GLOBAL_TABS = [
  { key: 'outline', label: '总纲' },
  { key: 'volumes', label: '分卷大纲' },
  { key: 'overview', label: '全季总览' },
  { key: 'settings', label: '设定' },
  { key: 'assets', label: '资产' },
  { key: 'names', label: '起名' },
] as const;
export type GlobalTabKey = typeof GLOBAL_TABS[number]['key'];

/** 单集制作阶段 Tab（集内） */
export const EPISODE_TABS = [
  { key: 'script', label: '剧本' },
  { key: 'shots', label: '分镜' },
  { key: 'tts', label: '配音' },
  { key: 'video', label: '视频' },
  { key: 'compose', label: '成片' },
] as const;
export type EpisodeTabKey = typeof EPISODE_TABS[number]['key'];

/** 文本已就绪的 text_status（与后端 TEXT_READY 对齐） */
export const TEXT_READY = ['scripted', 'confirmed'];
/** 媒体已推进的 status（与后端 MEDIA_READY 对齐） */
export const MEDIA_READY = ['assets_ready', 'shots_ready', 'voiced', 'video_ready', 'composed', 'exported'];

/** 集列表状态过滤（抽屉用）：待出本 / 已出本 / 已成片 */
export const EPISODE_FILTERS = [
  { key: 'all', label: '全部' },
  { key: 'no_text', label: '待出本' },
  { key: 'text_only', label: '已出本' },
  { key: 'filmed', label: '已成片' },
] as const;
export type EpisodeFilterKey = typeof EPISODE_FILTERS[number]['key'];

export interface EpisodeBriefLike {
  status?: string | null;
  text_status?: string | null;
  media_status?: string | null;
}

/** 集是否已出本（文本就绪） */
export function isTextReady(ep: EpisodeBriefLike | null | undefined): boolean {
  return TEXT_READY.includes(String(ep?.text_status || ''));
}

/** 集是否已成片（媒体推进到配音及以后；图文版/完整版都算） */
export function isFilmed(ep: EpisodeBriefLike | null | undefined): boolean {
  const m = String(ep?.media_status || '');
  if (m) return ['voiced', 'video_ready', 'composed', 'exported'].includes(m);
  // 兼容只有 status 的旧数据
  return ['voiced', 'video_ready', 'composed', 'exported'].includes(String(ep?.status || ''));
}

export function matchEpisodeFilter(ep: EpisodeBriefLike | null | undefined, filter: EpisodeFilterKey): boolean {
  if (filter === 'all') return true;
  const text = isTextReady(ep);
  const filmed = isFilmed(ep);
  if (filter === 'no_text') return !text;
  if (filter === 'text_only') return text && !filmed;
  return filmed; // filmed
}

/** 集列表项的进度语义（抽屉行右侧的小标签） */
export function episodeProgressMeta(ep: EpisodeBriefLike | null | undefined): { label: string; tone: Tone } {
  // W353：失败必须排在「已出本 / 已成片」之前。真实数据里第 13 集 status=failed 但
  // text_status 仍是 scripted，先判文本就绪会把它显示成「已出本」，看不出失败。
  if (String(ep?.status || '') === 'failed') return { label: '已失败', tone: 'bad' };
  if (isFilmed(ep)) return { label: '已成片', tone: 'ok' };
  if (isTextReady(ep)) return { label: '已出本', tone: 'cold' };
  return { label: '待出本', tone: 'muted' };
}

/* ============================ W353 · 失败原因人话化 ============================ */

export interface EpisodeFailureView {
  /** 一句话人话（第一行给用户看） */
  summary: string;
  /** 技术原文（界面折叠，默认收起） */
  detail: string;
  kind: 'script_precheck' | 'script' | 'other';
}

/** 后端 error 的机器前缀：RuntimeError / 剧本生成失败 / PrecheckBlocked / 第N集剧本自检未通过 */
const FAILURE_PREFIXES: RegExp[] = [
  /^RuntimeError:\s*/,
  /^剧本生成失败[：:]\s*/,
  /^PrecheckBlocked:\s*/,
  /^第\s*\d+\s*集剧本自检未通过[：:]\s*/,
];

function stripFailurePrefixes(raw: string): string {
  let out = raw.trim();
  for (let i = 0; i < 8; i++) {
    const before = out;
    for (const re of FAILURE_PREFIXES) out = out.replace(re, '');
    if (out === before) break;
  }
  return out.trim();
}

/**
 * W353：把集 `error` 翻成一句人话，原文单独留给「查看技术细节」。
 * 例：
 *   `RuntimeError: 剧本生成失败：PrecheckBlocked: 第23集剧本自检未通过：第23集·镜合计：
 *    各镜时长合计 122 秒，与目标 90 秒偏差超过 ±5%（必须落在 85.5–94.5 秒）`
 *   →「本集剧本自检没通过：镜头总时长 122 秒，超出 90±5%（85.5–94.5 秒）」
 * 认不出的规则不丢内容：去掉机器前缀后原样带上，技术原文仍可展开核对。
 */
export function episodeFailureView(raw?: string | null): EpisodeFailureView | null {
  const detail = String(raw ?? '').trim();
  if (!detail) return null;
  const body = stripFailurePrefixes(detail);
  const isPrecheck = /PrecheckBlocked|剧本自检未通过/.test(detail);

  // 规则 1：镜合计时长与目标偏差（真实数据第 23 集 122 秒 / ±5%；
  // 历史批次里也有 100 秒 / 10% 的写法，百分比不能写死成 5）
  const dur = body.match(
    /各镜时长合计\s*([\d.]+)\s*秒[，,]\s*与目标\s*([\d.]+)\s*秒偏差超过\s*±?([\d.]+)%(?:[（(]\s*必须落在\s*([\d.]+)\s*[–—\-~]\s*([\d.]+)\s*秒[）)])?/,
  );
  if (dur) {
    const target = Number(dur[2]);
    const pct = Number(dur[3]);
    const num = (v: number) => String(v.toFixed(1)).replace(/\.0$/, '');
    const lo = dur[4] ? dur[4] : num(target * (1 - pct / 100));
    const hi = dur[5] ? dur[5] : num(target * (1 + pct / 100));
    return {
      kind: 'script_precheck',
      summary: `本集剧本自检没通过：镜头总时长 ${dur[1]} 秒，超出 ${dur[2]}±${dur[3]}%（${lo}–${hi} 秒）`,
      detail,
    };
  }

  // 规则 2：30 秒窗口内对白轮次超限（真实数据第 7 / 13 集）
  // 「第 37–67 秒，涉及镜4、镜5…」拆成「窗口 + 涉及镜号」，别写成「涉及镜7内对白」
  const dlgWin = body.match(
    /本窗口（第\s*([\d.]+)\s*[–—\-~]\s*([\d.]+)\s*秒[，,]\s*涉及([^）]+)）内对白\s*(\d+)\s*轮[，,]\s*超过上限\s*(\d+)\s*轮[（(]超出\s*(\d+)\s*轮[）)][；;]\s*全集共\s*(\d+)\s*个\s*30\s*秒窗口超限/,
  );
  if (dlgWin) {
    return {
      kind: 'script_precheck',
      summary: `本集剧本自检没通过：第 ${dlgWin[1]}–${dlgWin[2]} 秒窗口内对白 ${dlgWin[4]} 轮（涉及${dlgWin[3].trim()}），超过上限 ${dlgWin[5]} 轮（超出 ${dlgWin[6]} 轮），全集共 ${dlgWin[7]} 个窗口超限。建议拆场不拆镜：把超出的对话分到下一场，镜数与单镜时长不变`,
      detail,
    };
  }
  const dlg = body.match(
    /本窗口（([^）]+)）内对白\s*(\d+)\s*轮[，,]\s*超过上限\s*(\d+)\s*轮[（(]超出\s*(\d+)\s*轮[）)][；;]\s*全集共\s*(\d+)\s*个\s*30\s*秒窗口超限/,
  );
  if (dlg) {
    return {
      kind: 'script_precheck',
      summary: `本集剧本自检没通过：${dlg[1]}，对白 ${dlg[2]} 轮，超过上限 ${dlg[3]} 轮（超出 ${dlg[4]} 轮），全集共 ${dlg[5]} 个窗口超限。建议拆场不拆镜：把超出的对话分到下一场，镜数与单镜时长不变`,
      detail,
    };
  }

  if (isPrecheck) return { kind: 'script_precheck', summary: `本集剧本自检没通过：${body}`, detail };
  if (/剧本/.test(detail)) return { kind: 'script', summary: `本集剧本生成失败：${body}`, detail };
  return { kind: 'other', summary: `本集生成失败：${body}`, detail };
}

/**
 * W360：全季总览「失败原因 / 状态」列的人话。
 * 与详情页红条共用 `episodeFailureView()`，**不允许在总览另写一套解析**；
 * 原文只作为 tooltip（`raw`），不直接铺进单元格。
 */
export function overviewFailureText(
  f: OverviewFailure | null | undefined,
): { text: string; raw: string } | null {
  const v = episodeFailureView(f?.reason);
  if (!v) return null;
  return { text: v.summary, raw: v.detail };
}

/* ============================ 双语 prompt 三段（阶段 1 骨架） ============================ */

export interface PromptSection {
  key: 'style_lock' | 'content' | 'negative';
  label: string;
  /** 文本内容；后端未提供时为 null，UI 显示「未提供」占位 */
  text: string | null;
  /** 字符数（按 text 实际长度；null 时为 0） */
  chars: number;
  /** 该段语言：英文段标注「由中文生成」 */
  lang: 'en' | 'zh';
}

export interface PromptView {
  sections: PromptSection[];
  /** 实际发送的拼接顺序（只读预览用） */
  order: string[];
  /** 是否至少有一段有内容 */
  hasAny: boolean;
  /** 英文段是否由中文生成（后端标注；未标注时按「有英文段即视为由中文生成」提示） */
  enGeneratedFromZh: boolean;
}

function pickText(v: unknown): string | null {
  if (typeof v === 'string' && v.trim()) return v;
  return null;
}

/** 取对象容器：非对象 / 数组一律当作没有 */
function asObj(v: unknown): Record<string, any> {
  return (v && typeof v === 'object' && !Array.isArray(v)) ? (v as Record<string, any>) : {};
}

/**
 * 从分镜对象解析 prompt 三段。
 *
 * 【后端契约】`_shot_public` 返回的容器名是 `prompt_json`，三段键为
 * `{style_lock, content_cn, negative}`（现阶段为空占位，阶段 2 才填值）。
 * 解析顺序（逐字段回退；任一段为空串都继续往下找，不被空占位遮蔽）：
 *   1. 容器：`shot.prompt_json` 优先，兼容旧 `shot.prompt`；
 *   2. 英文风格锁：`style_lock`（容器 → 顶层）；
 *   3. 中文内容：`content_cn` → `content`（容器 → 顶层）→ 现有字段 `image_prompt`；
 *   4. 英文对照：`content_en`（容器 → 顶层；后端 `prompt_json` 暂无此键，保持 null，**不编造**）；
 *   5. 负向词：`negative`（容器 → 顶层）。
 * 全部按可空处理：缺失即 null，UI 显示「未提供」，不做任何推断或补写。
 */
export function resolvePromptView(shot: Record<string, any> | null | undefined): PromptView {
  const s = shot || {};
  const pj = asObj(s.prompt_json); // 后端契约容器
  const pl = asObj(s.prompt);      // 旧容器（兼容）

  const styleLock = pickText(pj.style_lock) ?? pickText(pl.style_lock) ?? pickText(s.style_lock);
  const contentZh = pickText(pj.content_cn) ?? pickText(pj.content)
    ?? pickText(pl.content_cn) ?? pickText(pl.content)
    ?? pickText(s.content_cn) ?? pickText(s.content)
    ?? pickText(s.image_prompt);
  const contentEn = pickText(pj.content_en) ?? pickText(pl.content_en) ?? pickText(s.content_en);
  const negative = pickText(pj.negative) ?? pickText(pl.negative) ?? pickText(s.negative);

  const sections: PromptSection[] = [
    { key: 'style_lock', label: '英文风格锁', text: styleLock, chars: styleLock?.length ?? 0, lang: 'en' },
    { key: 'content', label: '中文内容', text: contentZh, chars: contentZh?.length ?? 0, lang: 'zh' },
    { key: 'negative', label: '负向词', text: negative, chars: negative?.length ?? 0, lang: 'en' },
  ];

  return {
    sections,
    order: ['style_lock', 'content', 'negative'],
    hasAny: sections.some(x => x.text),
    enGeneratedFromZh: !!(styleLock || contentEn || negative),
  };
}

/** 英文对照参考（中文内容段的英译）；后端 prompt_json 暂无 content_en 键，读不到就是 null */
export function resolveContentEn(shot: Record<string, any> | null | undefined): string | null {
  const s = shot || {};
  const pj = asObj(s.prompt_json);
  const pl = asObj(s.prompt);
  return pickText(pj.content_en) ?? pickText(pl.content_en) ?? pickText(s.content_en);
}

/* ============================ 创建结果展示（W111 产品规则） ============================ */

/**
 * 创建响应的宽松形状：字段可能缺失
 * （老后端、或幂等命中分支只回 aspect_ratio 与 creation_notes）。
 */
export interface CreationResultLike {
  aspect_ratio?: string | null;
  duration_target_sec?: number | string | null;
  creation_notes?: string[] | string | null;
}

export interface CreationSummary {
  /** 真实生效画幅（响应值）；响应没给就是 null，调用方不得回退到 drama_payload 推断值 */
  aspect: string | null;
  /** 真实生效单集时长（秒）；响应没给就是 null */
  duration: number | null;
  /** 后端给的产品规则说明；数组或字符串都归一成数组 */
  notes: string[];
  /** 一句话摘要（用于成功提示）；两个字段都缺时为 null，不报错 */
  line: string | null;
}

/**
 * 解析创建响应，供成功提示 / 工作台横幅展示。
 *
 * 展示必须以响应为准：灵感卡 `drama_payload` 里的画幅与时长只是内容模型的推断值，
 * 后端创建时画幅固定 9:16、单集时长默认/上限 120 秒；继续读推断值会让用户看到与成片不符的信息。
 * 字段缺失时安全回退为 null（老后端不报错），绝不抛异常。
 */
export function describeCreation(resp: CreationResultLike | null | undefined): CreationSummary {
  const r = resp || {};
  const aspect = typeof r.aspect_ratio === 'string' && r.aspect_ratio.trim() ? r.aspect_ratio.trim() : null;

  let duration: number | null = null;
  const rawDur = r.duration_target_sec;
  if (rawDur != null && rawDur !== '') {
    const n = Number(rawDur);
    if (Number.isFinite(n) && n > 0) duration = Math.round(n);
  }

  const notesRaw = r.creation_notes;
  const notes = Array.isArray(notesRaw)
    ? notesRaw.filter((x): x is string => typeof x === 'string' && x.trim() !== '')
    : (typeof notesRaw === 'string' && notesRaw.trim() ? [notesRaw.trim()] : []);

  const parts: string[] = [];
  if (aspect) parts.push(`画幅 ${aspect}`);
  if (duration != null) parts.push(`单集 ${duration} 秒`);

  return { aspect, duration, notes, line: parts.length ? parts.join(' · ') : null };
}

/**
 * 灵感导入时的单集时长预填：镜像后端创建规则（默认 120、封顶 120、下限 30）。
 * 只用于「从灵感带入」的预填，避免表单展示一个创建时会被产品规则改掉的推断值；
 * 用户在表单里手动填的值不受此限制（后端允许 30–600）。
 */
export function creationDurationFromPayload(raw: unknown): number {
  const DEFAULT = 120;
  const CAP = 120;
  const MIN = 30;
  if (raw == null || raw === '') return DEFAULT;
  const n = Number(raw);
  if (!Number.isFinite(n)) return DEFAULT;
  return Math.max(MIN, Math.min(CAP, Math.round(n)));
}

/* ---------- 手动新建：单集时长 >120 的后果提示（非阻断） ---------- */

/** 当前剧本模型稳定产出的时长（秒） */
export const MODEL_STABLE_DURATION_SEC = 120;
/** 后端时长自检的放行区间：缺口 10%–15% 才按实际回写，超过即连拦失败 */
export const DURATION_TOLERANCE_PCT = 10;

export interface DurationRisk {
  /** 是否超过模型稳定产出（需要给警告） */
  over: boolean;
  /** 缺口百分比（相对目标时长，与后端 deviation 同口径）；未超为 0 */
  gapPct: number;
  /** 常驻说明文案 */
  base: string;
  /** 超限时追加的警告文案；未超为空串 */
  warn: string;
  /** 提交成功后的提醒；未超为 null */
  afterCreate: ((sec: number) => string) | null;
}

/**
 * 单集时长风险提示（纯展示，不阻断提交）。
 *
 * 手动新建按用户填的值建项目（后端不封顶），但当前剧本模型稳定只产出约 120 秒；
 * 目标更长时成片时长自检会在缺口处连拦 3 次并失败（兜底只在 10%–15% 缺口放行）。
 * 缺口口径与后端一致：deviation = (target - actual) / target。
 */
export function durationRisk(sec: unknown): DurationRisk {
  const base = '当前剧本模型稳定产出约 120 秒；设置更长可能触发时长自检、连续失败。需要更长建议先换更强的剧本模型。';
  const n = Number(sec);
  const over = Number.isFinite(n) && n > MODEL_STABLE_DURATION_SEC;
  if (!over) {
    return { over: false, gapPct: 0, base, warn: '', afterCreate: null };
  }
  const gap = Math.round(((n - MODEL_STABLE_DURATION_SEC) / n) * 100);
  return {
    over: true,
    gapPct: gap,
    base,
    warn: `预计会被拦：模型产出约 ${MODEL_STABLE_DURATION_SEC} 秒，缺口 ${gap}% 超过 ${DURATION_TOLERANCE_PCT}% 容忍度`,
    afterCreate: (s: number) => `已按 ${s} 秒创建；若剧本阶段连续失败，请把目标时长调回 ${MODEL_STABLE_DURATION_SEC} 秒或换模型`,
  };
}

/* ---------- 创建结果暂存：详情页创建后立即跳工作台，说明不能随 toast 一起消失 ---------- */

const CREATION_STASH_KEY = 'drama:creation-result';
const CREATION_STASH_TTL_MS = 5 * 60 * 1000;

interface StashedCreation extends CreationSummary {
  projectId: string;
  at: number;
}

export function stashCreationResult(projectId: string, summary: CreationSummary): void {
  if (typeof window === 'undefined' || !projectId) return;
  // 只有真拿到产品规则说明（或真实画幅/时长）才暂存，避免老后端弹空横幅
  if (!summary.notes.length && !summary.line) return;
  try {
    const payload: StashedCreation = { ...summary, projectId, at: Date.now() };
    window.sessionStorage.setItem(CREATION_STASH_KEY, JSON.stringify(payload));
  } catch { /* sessionStorage 不可用（隐私模式等）时静默跳过 */ }
}

/** 取走某项目的创建结果（读后即清，避免重复弹）；过期或项目不匹配返回 null */
export function takeCreationResult(projectId: string): CreationSummary | null {
  if (typeof window === 'undefined' || !projectId) return null;
  try {
    const raw = window.sessionStorage.getItem(CREATION_STASH_KEY);
    if (!raw) return null;
    window.sessionStorage.removeItem(CREATION_STASH_KEY);
    const d = JSON.parse(raw) as StashedCreation;
    if (!d || d.projectId !== projectId) return null;
    if (!Number.isFinite(d.at) || Date.now() - d.at > CREATION_STASH_TTL_MS) return null;
    return {
      aspect: d.aspect ?? null,
      duration: d.duration ?? null,
      notes: Array.isArray(d.notes) ? d.notes : [],
      line: d.line ?? null,
    };
  } catch { return null; }
}

/* ============================ P0：分镜行镜头语言只读 chip ============================ */

export const UNKNOWN_LABEL = '未知';

/** 景别 5 档（后端已是中文枚举）；order 用于颜色深浅：特写最深 → 远景最浅 */
export const SHOT_SIZE_ORDER = ['特写', '近景', '中景', '全景', '远景'] as const;

/** 站位模式 → 中文 */
const STAGING_MODE_LABEL: Record<string, string> = {
  over_shoulder: '过肩', side_profile: '侧身', single: '单人',
  action: '动作', narration: '叙述',
};

/** 视线方向 → 箭头 + 中文（箭头省宽度） */
const EYELINE_DIRECTION_LABEL: Record<string, { arrow: string; text: string }> = {
  screen_left: { arrow: '←', text: '画左' },
  screen_right: { arrow: '→', text: '画右' },
  offscreen_left: { arrow: '←', text: '画外左' },
  offscreen_right: { arrow: '→', text: '画外右' },
  action_target: { arrow: '↗', text: '动作目标' },
  camera: { arrow: '◎', text: '看镜头' },
  none: { arrow: '·', text: '无' },
};

/** 镜头接触：默认 forbidden 不标（标出来才有信息量） */
const CAMERA_CONTACT_LABEL: Record<string, string> = {
  intent_pov: 'POV',
  intent_fourth_wall: '第四墙',
  hitl_override: '人工保留',
};

export interface ShotChip {
  key: 'shot_size' | 'staging' | 'eyeline' | 'contact';
  /** chip 上的维度名（景别 / 站位 / 视线 / 接触） */
  dim: string;
  /** 展示值；缺值时为「未知」 */
  value: string;
  /** 视线方向的前置箭头（无则空串） */
  arrow: string;
  /** 是否缺值（用于弱化样式） */
  unknown: boolean;
  /** 景别序号 0–4（用于颜色深浅）；非景别 chip 为 null */
  sizeOrder: number | null;
  /** 接触类 chip 需强调（POV / 第四墙 / 人工保留） */
  emphasis: boolean;
}

function pickStr(v: unknown): string {
  return typeof v === 'string' ? v.trim() : '';
}

/**
 * 分镜行 4 个只读 chip：景别｜站位｜视线→方向｜镜头接触。
 * 严格只读：只做取值与兜底，不产生任何写操作。
 * 缺值一律「未知」，不编造默认值；镜头接触默认 forbidden 不渲染（只显示 POV / 第四墙 / 人工保留）。
 */
export function shotLanguageChips(shot: Record<string, any> | null | undefined): ShotChip[] {
  const s = shot || {};
  const staging = (s.staging && typeof s.staging === 'object') ? s.staging : {};
  const eyeline = (s.eyeline && typeof s.eyeline === 'object') ? s.eyeline : {};

  const size = pickStr(s.shot_size);
  const sizeOrder = size ? SHOT_SIZE_ORDER.indexOf(size as typeof SHOT_SIZE_ORDER[number]) : -1;

  const mode = pickStr(staging.mode);
  const dirKey = pickStr(eyeline.direction);
  const dir = dirKey ? EYELINE_DIRECTION_LABEL[dirKey] : undefined;

  const contact = pickStr(eyeline.cameraContact);
  const contactLabel = contact ? CAMERA_CONTACT_LABEL[contact] : undefined;

  const chips: ShotChip[] = [
    {
      key: 'shot_size', dim: '景别', value: size || UNKNOWN_LABEL, arrow: '',
      unknown: !size, sizeOrder: sizeOrder >= 0 ? sizeOrder : null, emphasis: false,
    },
    {
      key: 'staging', dim: '站位', value: (mode && STAGING_MODE_LABEL[mode]) || UNKNOWN_LABEL, arrow: '',
      unknown: !mode || !STAGING_MODE_LABEL[mode], sizeOrder: null, emphasis: false,
    },
    {
      key: 'eyeline', dim: '视线',
      value: dir ? dir.text : UNKNOWN_LABEL,
      arrow: dir ? dir.arrow : '',
      unknown: !dir, sizeOrder: null, emphasis: false,
    },
  ];

  // 接触默认不标：forbidden / 缺值都不渲染
  if (contactLabel) {
    chips.push({
      key: 'contact', dim: '接触', value: contactLabel, arrow: '',
      unknown: false, sizeOrder: null, emphasis: true,
    });
  }
  return chips;
}

/* ============================ P0：全季总览只读矩阵 ============================ */

/** 契约 §4 `text_state` 枚举 → 文案（degraded / paused / failed 都要能显示） */
export const TEXT_STATE_LABEL: Record<string, string> = {
  not_started: '未开始',
  queued: '排队中',
  running: '生成中',
  ready: '已就绪',
  degraded: '降级',
  failed: '失败',
  paused: '已暂停',
};

/** 契约 §4 `media_state` 枚举 → 文案 */
export const MEDIA_STATE_LABEL: Record<string, string> = {
  not_started: '未开始',
  assets_running: '设定生成中',
  shots_running: '分镜图生成中',
  video_running: '视频生成中',
  ready: '视频就绪',
  partial: '部分完成',
  failed: '失败',
  composed: '已合成',
  blocked: '被拦截',
};

/** 契约 §4 `current_stage`：全季 phase（outline/volume_outline/episode_outline/script/shots）+ 媒体 stage */
export const OVERVIEW_STAGE_LABEL: Record<string, string> = {
  outline: '总纲',
  volume_outline: '卷纲',
  episode_outline: '集纲',
  script: '剧本',
  shots: '分镜',
  assets: '设定',
  tts: '配音',
  video: '视频',
  compose: '合成',
};

function labelOf(map: Record<string, string>, raw: string): string {
  if (!raw) return UNKNOWN_LABEL;
  return map[raw] || raw; // 未知枚举原样显示，不吞掉
}

export interface OverviewFailure {
  phase: string;
  reason: string;
  since: string;
}

export interface OverviewCursor {
  phase: string;
  volumeIndex: number | null;
  episodeId: string;
  taskId: string;
  updatedAt: string;
}

export interface OverviewRow {
  id: string;
  /** 数组序号（后端 idx） */
  idx: number;
  /** 集序号（第 N 集）；缺失时回退 idx */
  episodeNumber: number;
  title: string;
  /** 集自身状态（draft / scripted / … / failed）；只读，用于失败状态点 */
  status: string;
  /** W353：集状态 failed。失败原因可能来自任务级 failure，也可能只在集自身 error 上 */
  failed: boolean;
  /** W355：集级失败事实（与详情接口 `error` 同源）；无则空串 */
  error: string;
  /** 原始枚举值（组件据此上色）；缺失为空串 */
  textState: string;
  mediaState: string;
  currentStage: string;
  /** 映射后的文案；缺失为「未知」 */
  textLabel: string;
  mediaLabel: string;
  stageLabel: string;
  /** 失败详情；无值不渲染 */
  failure: OverviewFailure | null;
  /** 停在第几集（episode_id，由组件解析成第 N 集）；无则空串 */
  stalledAtEpisodeId: string;
  cursor: OverviewCursor | null;
  /** 可比率；无则 null */
  comparableRatio: number | null;
  /** W344：非失败集的进度列（已生成 / 未生成 / 待重生成；都不匹配为空串） */
  progressLabel: string;
  /** 契约字段是否仍缺失（老数据 / ctx 缺失时后端返回 null） */
  pendingContract: boolean;
}

/**
 * 总览行投影（契约 §4）。
 * 字段缺失一律「未知」，不用 status / text_status 臆测 text_state / media_state。
 * 集序号优先 `episode_number`，缺失回退 `idx`。
 */
export function overviewRow(ep: Record<string, any> | null | undefined): OverviewRow {
  const e = ep || {};
  const textState = pickStr(e.text_state);
  const mediaState = pickStr(e.media_state);
  const currentStage = pickStr(e.current_stage);
  const f = (e.failure && typeof e.failure === 'object') ? e.failure : null;
  const c = (e.cursor && typeof e.cursor === 'object') ? e.cursor : null;
  const ratio = e.comparable_ratio;
  const num = Number(e.episode_number);
  const stalled = pickStr(e.stalled_at_episode);
  const epError = pickStr(e.error);
  const failed = String(e.status || '') === 'failed';
  // W344：季级 failure 会出现在每一集的 brief 上，其它集不能显示同一条原因。
  // W360：failed 集的失败事实在 `episode.error`（W355 已加入 brief，详情页读的是同一字段），
  // 必须优先用它——总览与详情才能逐字一致，也不会被更旧的季游标覆盖。
  const ownFailure = failed && epError
    ? { phase: f ? pickStr(f.phase) : '', reason: epError, since: f ? pickStr(f.since) : '' }
    : (f && (!stalled || stalled === String(e.id || '')) ? f : null);

  return {
    id: String(e.id || ''),
    idx: Number(e.idx) || 0,
    episodeNumber: Number.isFinite(num) && num > 0 ? num : (Number(e.idx) || 0),
    title: pickStr(e.title),
    status: pickStr(e.status),
    failed,
    error: epError,
    textState,
    mediaState,
    currentStage,
    textLabel: labelOf(TEXT_STATE_LABEL, textState),
    mediaLabel: labelOf(MEDIA_STATE_LABEL, mediaState),
    stageLabel: labelOf(OVERVIEW_STAGE_LABEL, currentStage),
    failure: ownFailure
      ? { phase: pickStr(ownFailure.phase), reason: pickStr(ownFailure.reason), since: pickStr(ownFailure.since) }
      : null,
    stalledAtEpisodeId: stalled,
    progressLabel: overviewProgressLabel(textState, mediaState),
    cursor: c ? {
      phase: pickStr(c.phase),
      volumeIndex: (typeof c.volume_index === 'number' && Number.isFinite(c.volume_index)) ? c.volume_index : null,
      episodeId: pickStr(c.episode_id),
      taskId: pickStr(c.task_id),
      updatedAt: pickStr(c.updated_at),
    } : null,
    comparableRatio: (typeof ratio === 'number' && Number.isFinite(ratio)) ? ratio : null,
    pendingContract: !textState || !mediaState,
  };
}


/** 全季总览「失败原因」列的互补文案：非本集失败时显示自己的进度（W344） */
export function overviewProgressLabel(textState: string, mediaState: string): string {
  const t = String(textState || '');
  const m = String(mediaState || '');
  // 成片/视频已就绪 → 已生成
  if (m === 'ready' || m === 'composed') return '已生成';
  // 有坏产物/降级优先于「剧本已出」：否则会掩盖需要重做的集
  if (m === 'partial' || m === 'failed' || m === 'blocked' || t === 'degraded' || t === 'failed') return '待重生成';
  // 剧本已出（text ready）也算「已生成」：真实项目里 1–26 集就是这样，还没跑媒体
  if (t === 'ready' || t === 'scripted') return '已生成';
  if (!t && !m) return '';
  if (t === 'not_started' || t === 'paused' || t === 'draft') return '未生成';
  return '';
}

/**
 * W344：单集显示标题。
 * 「第 N 集」是集号占位，不是标题；未生成/未命名的集显示「第 N 集（未命名）」，
 * 集号本身在界面上另有一处显示，两者不混。
 */
export function episodeDisplayTitle(title: unknown, idx: unknown): string {
  const n = Number(idx) || 0;
  const raw = String(title ?? '').trim();
  const isPlaceholder = !raw || /^第\s*\d+\s*集$/.test(raw);
  if (isPlaceholder) return `第 ${n || '?'} 集（未命名）`;
  return raw;
}

/**
 * 总览顶部的游标条：当前卷 / 集 / 阶段。
 * 取第一条有游标的行；episodeId 由调用方解析成第 N 集（此处不解析主键）。
 */
export function overviewCursor(
  rows: OverviewRow[],
  resolveEpisode?: (id: string) => string,
): { volume: string; episode: string; phase: string } {
  const hit = rows.find(r => r.cursor);
  if (!hit || !hit.cursor) {
    return { volume: UNKNOWN_LABEL, episode: UNKNOWN_LABEL, phase: UNKNOWN_LABEL };
  }
  const c = hit.cursor;
  return {
    phase: c.phase ? labelOf(OVERVIEW_STAGE_LABEL, c.phase) : UNKNOWN_LABEL,
    volume: c.volumeIndex ? `第 ${c.volumeIndex} 卷` : UNKNOWN_LABEL,
    episode: c.episodeId ? (resolveEpisode ? resolveEpisode(c.episodeId) : c.episodeId) : UNKNOWN_LABEL,
  };
}

/* ============================ 内容可编辑（契约 §A / §B） ============================ */

export type ContentTargetType =
  | 'project_outline' | 'asset_profile' | 'asset_state' | 'volume_outline'
  | 'episode_outline' | 'episode_script' | 'shot_prompts';

export interface ContentFieldDef {
  key: string;
  label: string;
  /**
   * text=单行；longtext=多行；lines=每行一项（string[]，行列表编辑器）；
   * json=对象/数组 JSON；objectList=对象数组（逐项字段化）；
   * assetRef=单个资产引用（下拉）；assetRefs=多个资产引用（多选）
   */
  kind: 'text' | 'longtext' | 'lines' | 'json' | 'objectList' | 'assetRef' | 'assetRefs';
  required: boolean;
  hint?: string;
  /** 字段在 content 里的路径；缺省为 [key]（如 ['desc','locked_prompt']、['voice','voice_id']） */
  path?: string[];
  /** kind='objectList' 时每一项的字段定义 */
  itemFields?: ContentFieldDef[];
  /** assetRef / assetRefs：可选资产类型（scene / character） */
  assetKind?: string;
}

export interface ContentTypeDef {
  type: ContentTargetType;
  label: string;
  /** 契约 A.4 的必需键 */
  requiredKeys: string[];
  fields: ContentFieldDef[];
}

/** 七类内容（契约 A.1 / A.2 / A.4）。分镜图与分镜视频提示词同属 shot_prompts 的两个字段。 */
export const CONTENT_TYPES: ContentTypeDef[] = [
  {
    type: 'project_outline', label: '全局大纲',
    requiredKeys: ['synopsis', 'selling_points'],
    fields: [
      { key: 'title', label: '标题', kind: 'text', required: false },
      { key: 'logline', label: '一句话卖点', kind: 'text', required: false },
      { key: 'synopsis', label: '故事简介', kind: 'longtext', required: true },
      { key: 'selling_points', label: '核心看点', kind: 'lines', required: true, hint: '每行一条' },
      { key: 'protagonist', label: '主角', kind: 'text', required: false },
      { key: 'antagonist_force', label: '主要阻力', kind: 'text', required: false },
      { key: 'theme', label: '主题', kind: 'longtext', required: false },
      { key: 'hook', label: '钩子', kind: 'longtext', required: false },
      { key: 'genre_taste', label: '题材与口味', kind: 'text', required: false },
    ],
  },
  {
    type: 'asset_profile', label: '角色/场景/道具设定',
    requiredKeys: ['name', 'profile', 'desc'],
    fields: [
      { key: 'name', label: '名称', kind: 'text', required: true },
      { key: 'role_type', label: '类型', kind: 'text', required: false },
      { key: 'gender', label: '性别', kind: 'text', required: false },
      { key: 'drama_function', label: '戏剧作用', kind: 'longtext', required: false },
      { key: 'profile.profile', label: '人物设定', kind: 'longtext', required: false, path: ['profile', 'profile'] },
      { key: 'profile.speech_style', label: '语言风格', kind: 'text', required: false, path: ['profile', 'speech_style'] },
      { key: 'profile.speech_flaw', label: '说话的破绽', kind: 'text', required: false, path: ['profile', 'speech_flaw'] },
      { key: 'profile.memory_hook', label: '设定记忆点', kind: 'longtext', required: false, path: ['profile', 'memory_hook'] },
      { key: 'profile.arc', label: '弧光', kind: 'text', required: false, path: ['profile', 'arc'] },
      { key: 'profile.under_pressure', label: '被逼急时怎么做', kind: 'text', required: false, path: ['profile', 'under_pressure'] },
      { key: 'profile.addressing_rules', label: '称呼规则', kind: 'text', required: false, path: ['profile', 'addressing_rules'] },
      { key: 'profile.tags', label: '标签', kind: 'lines', required: false, path: ['profile', 'tags'], hint: '每行一条' },
      { key: 'profile.first_episode', label: '首次出场（集号）', kind: 'text', required: false, path: ['profile', 'first_episode'] },
      { key: 'profile.key_episodes', label: '关键集次', kind: 'lines', required: false, path: ['profile', 'key_episodes'], hint: '每行一个集号' },
      { key: 'profile.action_constraints', label: '空间对行动的限制', kind: 'longtext', required: false, path: ['profile', 'action_constraints'] },
      { key: 'profile.reusable_positions', label: '可复用动作位置', kind: 'longtext', required: false, path: ['profile', 'reusable_positions'] },
      { key: 'desc.locked_prompt', label: '外观锚描述', kind: 'longtext', required: false, path: ['desc', 'locked_prompt'] },
      { key: 'voice.voice_id', label: '音色 ID', kind: 'text', required: false, path: ['voice', 'voice_id'] },
      { key: 'voice.speed', label: '语速', kind: 'text', required: false, path: ['voice', 'speed'] },
      { key: 'voice.pitch', label: '音调', kind: 'text', required: false, path: ['voice', 'pitch'] },
    ],
  },
  {
    type: 'asset_state', label: '角色卡描述',
    requiredKeys: ['label', 'locked_prompt', 'overrides'],
    fields: [
      { key: 'label', label: '状态名', kind: 'text', required: true },
      { key: 'locked_prompt', label: '外观锚描述', kind: 'longtext', required: true },
    ],
  },
  {
    type: 'volume_outline', label: '卷纲',
    requiredKeys: ['title', 'summary'],
    fields: [
      { key: 'title', label: '卷标题', kind: 'text', required: true },
      { key: 'summary', label: '卷摘要', kind: 'longtext', required: true },
    ],
  },
  {
    type: 'episode_outline', label: '集纲',
    requiredKeys: ['title', 'logline', 'outline'],
    fields: [
      { key: 'title', label: '本集标题', kind: 'text', required: true },
      { key: 'logline', label: '本集一句话', kind: 'longtext', required: true },
      { key: 'outline.conflict', label: '本集核心冲突', kind: 'longtext', required: false, path: ['outline', 'conflict'] },
      { key: 'outline.key_events', label: '关键事件', kind: 'lines', required: false, path: ['outline', 'key_events'], hint: '每行一条' },
      { key: 'outline.closing_hook', label: '本集结尾钩子', kind: 'longtext', required: false, path: ['outline', 'closing_hook'] },
      { key: 'outline.characters', label: '出场人物', kind: 'lines', required: false, path: ['outline', 'characters'], hint: '每行一个名字' },
    ],
  },
  {
    type: 'episode_script', label: '剧本',
    requiredKeys: ['script', 'scenes'],
    fields: [
      { key: 'script.atmosphere', label: '核心氛围', kind: 'longtext', required: false, path: ['script', 'atmosphere'] },
      { key: 'script.beats', label: '节拍', kind: 'lines', required: false, path: ['script', 'beats'], hint: '每行一条' },
      { key: 'script.hook', label: '本集钩子', kind: 'longtext', required: false, path: ['script', 'hook'] },
      { key: 'script.carry_over', label: '承接上集', kind: 'longtext', required: false, path: ['script', 'carry_over'] },
      {
        key: 'scenes', label: '分场正文', kind: 'objectList', required: true,
        hint: '每场一组字段；至少 1 场',
        itemFields: [
          { key: 'scene_no', label: '场号', kind: 'text', required: false },
          { key: 'time', label: '时间', kind: 'text', required: false },
          { key: 'scene_asset_id', label: '场景', kind: 'assetRef', required: false, assetKind: 'scene' },
          { key: 'characters', label: '出场人物', kind: 'assetRefs', required: false, assetKind: 'character' },
          { key: 'content', label: '正文', kind: 'longtext', required: false },
        ],
      },
    ],
  },
  {
    type: 'shot_prompts', label: '分镜提示词',
    requiredKeys: ['image_prompt', 'video_prompt'],
    fields: [
      { key: 'image_prompt', label: '分镜图提示词', kind: 'longtext', required: true, hint: '留空 = 回到 AI 稿' },
      { key: 'video_prompt', label: '分镜视频提示词', kind: 'longtext', required: true, hint: '留空 = 回到 AI 稿' },
    ],
  },
];

export function contentTypeDef(t: string | null | undefined): ContentTypeDef | null {
  return CONTENT_TYPES.find(x => x.type === t) || null;
}

/** 表单值 → content；JSON 解析失败或必填为空时返回错误 */
export function buildContent(
  def: ContentTypeDef,
  values: Record<string, string>,
): { ok: true; content: Record<string, unknown> } | { ok: false; error: string } {
  const content: Record<string, unknown> = {};
  for (const f of def.fields) {
    const raw = (values[f.key] ?? '').trim();
    if (f.kind === 'lines') {
      content[f.key] = raw ? raw.split('\n').map(x => x.trim()).filter(Boolean) : [];
    } else if (f.kind === 'json') {
      if (!raw) {
        if (f.required) return { ok: false, error: `「${f.label}」必填` };
        content[f.key] = f.key === 'scenes' ? [] : {};
        continue;
      }
      try {
        content[f.key] = JSON.parse(raw);
      } catch (e) {
        return { ok: false, error: `「${f.label}」JSON 解析失败：${String((e as any)?.message || e)}` };
      }
    } else {
      content[f.key] = raw;
    }
    if (f.required) {
      const v = content[f.key];
      const empty = v == null || v === '' || (Array.isArray(v) && v.length === 0);
      if (empty) return { ok: false, error: `「${f.label}」必填` };
    }
  }
  return { ok: true, content };
}

/* ---------- 字段化编辑：路径读写 / 合并保存 / 未知键 / JSON 报错定位 ---------- */

export function deepClone<T>(v: T): T {
  try { return JSON.parse(JSON.stringify(v ?? null)); } catch { return (v as any); }
}

export function getPath(obj: any, path: string[]): unknown {
  let cur: any = obj;
  for (const k of path) {
    if (cur == null || typeof cur !== 'object') return undefined;
    cur = cur[k];
  }
  return cur;
}

/** 写入路径（中间层缺失时补对象；数组下标按字符串键处理） */
export function setPath(obj: any, path: string[], value: unknown): any {
  if (!path.length) return obj;
  let cur = obj;
  for (let i = 0; i < path.length - 1; i++) {
    const k = path[i];
    if (cur[k] == null || typeof cur[k] !== 'object') cur[k] = {};
    cur = cur[k];
  }
  cur[path[path.length - 1]] = value;
  return obj;
}

/** 粗定位 JSON 语法错误位置（V8 报错不带 position 时兜底）；找不到返回 -1 */
export function findJsonErrorPos(raw: string): number {
  const n = raw.length;
  let i = 0, inStr = false, esc = false;
  let prev = ''; // 上一个有效字符
  while (i < n) {
    const ch = raw[i];
    if (inStr) {
      if (esc) esc = false;
      else if (ch === '\\') esc = true;
      else if (ch === '"') inStr = false;
      i++; continue;
    }
    if (ch === '"') { inStr = true; prev = '"'; i++; continue; }
    if (ch === ' ' || ch === '\n' || ch === '\t' || ch === '\r') { i++; continue; }
    if (ch === '}' || ch === ']') {
      // 逗号/冒号/开括号后直接闭合 → 缺值或尾逗号
      if (prev === ',' || prev === ':' || prev === '{' || prev === '[' || prev === '') return i;
      prev = ch; i++; continue;
    }
    if (ch === ',') {
      if (prev === ',' || prev === ':' || prev === '{' || prev === '[' || prev === '') return i;
      prev = ch; i++; continue;
    }
    if (ch === '{' || ch === '[' || ch === ':') { prev = ch; i++; continue; }
    if (/[0-9a-zA-Z.+\-]/.test(ch)) {
      while (i < n && /[0-9a-zA-Z.+\-]/.test(raw[i])) i++;
      prev = 'v'; continue;
    }
    return i; // 非法字符
  }
  if (inStr) return n;   // 字符串未闭合
  if (prev === ',' || prev === ':') return n; // 末尾缺值
  return -1;
}

/** JSON 解析错误 → 带行号/列号的提示；成功返回 null */
export function jsonParseError(raw: string): string | null {
  try { JSON.parse(raw); return null; } catch (e: any) {
    const msg = String(e?.message || 'JSON 解析失败');
    let pos = -1;
    const m = msg.match(/position\s+(\d+)/i);
    if (m) pos = Number(m[1]);
    if (pos < 0) pos = findJsonErrorPos(raw);
    if (pos >= 0) {
      const before = raw.slice(0, pos);
      const line = before.split('\n').length;
      const col = pos - before.lastIndexOf('\n');
      return `第 ${line} 行第 ${col} 列：${msg}`;
    }
    return msg;
  }
}

function fieldPath(f: ContentFieldDef): string[] { return f.path && f.path.length ? f.path : [f.key]; }

/** 表单值 → content（按 path 写入；objectList 由 lists 提供） */
export function toFormValues(
  def: ContentTypeDef,
  content: Record<string, any> | null | undefined,
): Record<string, string> {
  const c = content || {};
  const out: Record<string, string> = {};
  for (const f of def.fields) {
    if (f.kind === 'objectList') continue; // 列表单独存
    const v = getPath(c, fieldPath(f));
    if (v == null) out[f.key] = '';
    else if (f.kind === 'lines') out[f.key] = Array.isArray(v) ? v.join('\n') : String(v);
    else if (f.kind === 'json') out[f.key] = typeof v === 'string' ? v : JSON.stringify(v, null, 2);
    else out[f.key] = String(v);
  }
  return out;
}

/** 列表字段的当前行（缺省空数组） */
export function listRows(
  def: ContentTypeDef,
  content: Record<string, any> | null | undefined,
): Record<string, Record<string, any>[]> {
  const c = content || {};
  const out: Record<string, Record<string, any>[]> = {};
  for (const f of def.fields) {
    if (f.kind !== 'objectList') continue;
    const v = getPath(c, fieldPath(f));
    out[f.key] = Array.isArray(v) ? v.map(x => (x && typeof x === 'object' ? { ...x } : {})) : [];
  }
  return out;
}

/** 未被字段覆盖的键（收进「高级（原始 JSON）」只读区，绝不丢弃） */
export function uncoveredEntries(
  def: ContentTypeDef,
  content: Record<string, any> | null | undefined,
): { path: string; value: unknown }[] {
  const c = content || {};
  const covered = new Set<string>();
  for (const f of def.fields) {
    const p = fieldPath(f);
    covered.add(p.join('.'));
    if (p.length > 1) covered.add(p[0]); // 顶层容器整体算被覆盖（其未知子键另算）
  }
  const out: { path: string; value: unknown }[] = [];
  const walk = (obj: any, prefix: string[], depth: number) => {
    if (!obj || typeof obj !== 'object' || Array.isArray(obj)) return;
    for (const k of Object.keys(obj)) {
      const p = [...prefix, k];
      const key = p.join('.');
      const v = obj[k];
      const isObj = v && typeof v === 'object' && !Array.isArray(v);
      if (covered.has(key)) {
        // 叶子字段直接跳过；被字段覆盖的容器（如 profile/desc/voice）要继续往里走，
        // 否则它下面未字段化的键会被漏掉
        if (isObj && depth < 3) walk(v, p, depth + 1);
        continue;
      }
      // 下划线开头的系统键（_sources / _locked_by_user）整体显示，不再拆碎
      if (k.startsWith('_')) { out.push({ path: key, value: v }); continue; }
      if (isObj && depth < 3) { walk(v, p, depth + 1); continue; }
      out.push({ path: key, value: v });
    }
  };
  walk(c, [], 0);
  return out;
}

/**
 * 合并保存：在原 content 基础上按字段路径写入，未覆盖的键原样保留。
 * 任何 JSON 解析失败都阻止保存并给出行号/字段名，不静默写坏。
 */
export function mergeContent(
  def: ContentTypeDef,
  values: Record<string, string>,
  base: Record<string, any> | null | undefined,
  lists?: Record<string, Record<string, any>[]>,
): { ok: true; content: Record<string, unknown>; notes?: string[] } | { ok: false; error: string } {
  const content: any = deepClone(base || {});
  const notes: string[] = [];
  for (const f of def.fields) {
    const path = fieldPath(f);
    if (f.kind === 'objectList') {
      const rows = (lists && lists[f.key]) || [];
      if (f.required && rows.length === 0) return { ok: false, error: `「${f.label}」至少需要 1 项` };
      // 列表项：只覆盖 itemFields 里声明的键，项内未知键保留
      const merged = rows.map((row, idx) => {
        const next: any = { ...(row || {}) };
        for (const it of f.itemFields || []) {
          const cur = next[it.key];
          if (it.kind === 'assetRef') {
            const v = String(cur ?? '').trim();
            next[it.key] = v === '' ? null : (Number.isFinite(Number(v)) ? Number(v) : v);
            continue;
          }
          if (it.kind === 'assetRefs') {
            const arr = Array.isArray(cur) ? cur : (cur == null || cur === '' ? [] : [cur]);
            next[it.key] = Array.from(new Set(arr.map((x: any) => String(x).trim()).filter(Boolean)))
              .map((x: string) => (Number.isFinite(Number(x)) ? Number(x) : x));
            continue;
          }
          const raw = String(cur ?? '').trim();
          if (it.kind === 'lines') {
            const src = Array.isArray(cur) ? cur.map(String) : raw.split('\n');
            const norm = normalizeLines(src);
            if (norm.duplicates) notes.push(`「${f.label}」第 ${idx + 1} 项的「${it.label}」有 ${norm.duplicates} 条重复已去重`);
            next[it.key] = norm.items;
          } else if (it.kind === 'json') {
            if (!raw) { next[it.key] = {}; continue; }
            const err = jsonParseError(raw);
            if (err) return { __error: `「${f.label}」第 ${idx + 1} 项的「${it.label}」${err}` };
            next[it.key] = JSON.parse(raw);
          } else next[it.key] = raw;
        }
        return next;
      });
      const bad = merged.find((r: any) => r && r.__error);
      if (bad) return { ok: false, error: String((bad as any).__error) };
      setPath(content, path, merged);
      continue;
    }
    const raw = (values[f.key] ?? '').trim();
    if (f.kind === 'lines') {
      const src = Array.isArray((values as any)[f.key]) ? (values as any)[f.key] : raw.split('\n');
      const norm = normalizeLines(src);
      if (norm.duplicates) notes.push(`「${f.label}」有 ${norm.duplicates} 条重复已去重`);
      setPath(content, path, norm.items);
    } else if (f.kind === 'assetRef') {
      setPath(content, path, raw === '' ? null : (Number.isFinite(Number(raw)) ? Number(raw) : raw));
    } else if (f.kind === 'assetRefs') {
      const src = Array.isArray((values as any)[f.key]) ? (values as any)[f.key] : raw.split('\n');
      const ids = Array.from(new Set((src as any[]).map((x: any) => String(x).trim()).filter(Boolean)));
      setPath(content, path, ids.map((x: string) => (Number.isFinite(Number(x)) ? Number(x) : x)));
    } else if (f.kind === 'json') {
      if (!raw) {
        if (f.required) return { ok: false, error: `「${f.label}」必填` };
        setPath(content, path, path[path.length - 1] === 'scenes' ? [] : {});
        continue;
      }
      const err = jsonParseError(raw);
      if (err) return { ok: false, error: `「${f.label}」${err}` };
      setPath(content, path, JSON.parse(raw));
    } else {
      setPath(content, path, raw);
    }
    if (f.required) {
      const v = getPath(content, path);
      const empty = v == null || v === '' || (Array.isArray(v) && v.length === 0);
      if (empty) return { ok: false, error: `「${f.label}」必填` };
    }
  }
  // 契约必需键兜底：原对象里没有就补空值，避免服务端 422
  for (const k of def.requiredKeys) {
    if (content[k] === undefined) {
      content[k] = k === 'scenes' || k === 'selling_points' ? [] : (k === 'profile' || k === 'desc' || k === 'overrides' || k === 'script' || k === 'outline' ? {} : '');
    }
  }
  return notes.length ? { ok: true, content, notes } : { ok: true, content };
}

/* ---------- 冲突（409，契约 B.3） ---------- */

export interface ContentConflict {
  detail: string;
  code: string;
  currentVersion: number | null;
  currentHash: string;
  currentUpdatedAt: string;
  etag: string;
}

/**
 * 归一化内容接口错误体。
 * 真实后端把错误放在 `detail` 对象里（`{"detail": {"detail": "...", "code": "..."}}`），
 * 契约文档写的是平铺；两种都认，避免上线后弹窗读不到 code。
 */
export function normalizeContentError(body: any): { code: string; message: string; payload: any } {
  if (!body || typeof body !== 'object') return { code: '', message: '', payload: {} };
  const nested = (body.detail && typeof body.detail === 'object') ? body.detail : null;
  const payload = nested || body;
  const code = String(payload.code || body.code || '');
  const message = String(
    (typeof body.detail === 'string' ? body.detail : '') || payload.detail || payload.message || '',
  );
  return { code, message, payload };
}

/** 解析 409 响应体；不是内容冲突返回 null */
export function parseConflict(body: any): ContentConflict | null {
  const { code, message, payload } = normalizeContentError(body);
  if (code !== 'CONTENT_VERSION_CONFLICT' && code !== 'CONTENT_LOCKED') return null;
  const n = Number(payload.current_version);
  return {
    detail: message || '内容已被其他修改更新，请刷新后重试',
    code,
    currentVersion: Number.isFinite(n) ? n : null,
    currentHash: String(payload.current_content_hash || ''),
    currentUpdatedAt: String(payload.current_updated_at || ''),
    etag: String(payload.etag || ''),
  };
}

/** 保存失败后的下一步动作（纯函数，便于单测） */
export type SaveRetryPlan =
  | { action: 'conflict'; version: number | null }
  | { action: 'locked' }
  | { action: 'need_version' }
  | { action: 'none'; message: string };

export function planSaveRetry(body: any): SaveRetryPlan {
  const { code, message, payload } = normalizeContentError(body);
  if (code === 'CONTENT_LOCKED') return { action: 'locked' };
  if (code === 'CONTENT_VERSION_CONFLICT') {
    const n = Number(payload.current_version);
    return { action: 'conflict', version: Number.isFinite(n) ? n : null };
  }
  if (code === 'CONTENT_VERSION_REQUIRED') return { action: 'need_version' };
  return { action: 'none', message: message || '保存失败' };
}

/** 待重生成徽标：只有 GET 明确给 stale 才显示确定态，缺失一律「未知」，不臆测 */
export function staleBadge(v: unknown): { label: string; determinate: boolean } {
  if (v === true) return { label: '待重生成', determinate: true };
  if (v === false) return { label: '无需重生成', determinate: true };
  return { label: UNKNOWN_LABEL, determinate: false };
}

/* ---------- 下游失效与三选一（契约 A.5） ---------- */

export interface InvalidationView {
  id: number;
  status: string;
  episodeIds: string[];
  shotIds: string[];
  options: string[];
  episodeCount: number;
  shotCount: number;
  pending: boolean;
}

export function parseInvalidation(raw: any): InvalidationView | null {
  if (!raw || typeof raw !== 'object') return null;
  const id = Number(raw.id);
  if (!Number.isFinite(id)) return null;
  const eps = Array.isArray(raw.affected_episode_ids) ? raw.affected_episode_ids.map(String) : [];
  const shots = Array.isArray(raw.affected_shot_ids) ? raw.affected_shot_ids.map(String) : [];
  const status = String(raw.status || 'pending');
  return {
    id,
    status,
    episodeIds: eps,
    shotIds: shots,
    options: Array.isArray(raw.options) ? raw.options.map(String) : ['keep_all', 'discard_all', 'discard_selected'],
    episodeCount: eps.length,
    shotCount: shots.length,
    pending: status === 'pending',
  };
}

export type InvalidationDecision = 'keep_all' | 'discard_all' | 'discard_selected';

export const INVALIDATION_DECISIONS: { key: InvalidationDecision; label: string; desc: string }[] = [
  { key: 'keep_all', label: '全部保留', desc: '保留现有下游产物，只清 stale 标记；不提交任何任务' },
  { key: 'discard_all', label: '全部作废', desc: '受影响集/镜全部标 stale，由你手动触发生成' },
  { key: 'discard_selected', label: '只作废所选集', desc: '仅所选集标 stale，其余按保留处理' },
];

/** 三选一请求体；discard_selected 必须带集号 */
export function buildResolveBody(
  decision: InvalidationDecision,
  episodeIds: string[],
  note?: string,
): { ok: true; body: Record<string, unknown> } | { ok: false; error: string } {
  const body: Record<string, unknown> = { decision };
  if (decision === 'discard_selected') {
    if (!episodeIds.length) return { ok: false, error: '请至少选择一集' };
    body.episode_ids = episodeIds;
  }
  if (note && note.trim()) body.note = note.trim().slice(0, 512);
  return { ok: true, body };
}

/* ---------- 版本历史（契约 B.1 / B.4） ---------- */

export interface ContentVersionItem {
  version: number;
  contentHash: string;
  source: string; // ai / human / rollback
  baseVersion: number | null;
  taskId: string;
  editNote: string;
  locked: boolean;
  createdAt: string;
}

export function parseVersionItem(raw: any): ContentVersionItem | null {
  if (!raw || typeof raw !== 'object') return null;
  const v = Number(raw.version);
  if (!Number.isFinite(v)) return null;
  const base = Number(raw.base_version);
  return {
    version: v,
    contentHash: String(raw.content_hash || ''),
    source: String(raw.source || 'ai'),
    baseVersion: Number.isFinite(base) ? base : null,
    taskId: String(raw.task_id || ''),
    editNote: String(raw.edit_note || ''),
    locked: !!raw.locked,
    createdAt: String(raw.created_at || ''),
  };
}

export function parseVersionList(raw: any): { items: ContentVersionItem[]; total: number } {
  const arr = Array.isArray(raw) ? raw : (Array.isArray(raw?.items) ? raw.items : []);
  const items = (arr as any[]).map(parseVersionItem).filter((x): x is ContentVersionItem => !!x);
  const total = Number(raw?.total);
  return { items, total: Number.isFinite(total) ? total : items.length };
}

/** AI 最后写入时间：版本列表里 source==='ai' 的最新一条 */
export function lastAiWriteAt(items: ContentVersionItem[]): string {
  const ai = items.filter(x => x.source === 'ai');
  if (!ai.length) return '';
  return ai.reduce((a, b) => (a.createdAt >= b.createdAt ? a : b)).createdAt;
}

/* ============================ 出图候选与 blocked 放行（P5 前端） ============================ */

/** blocked 原因码（后端 shots.py 写 `error = "{code}: {detail}"`） */
export const BLOCKED_REASON_LABEL: Record<string, string> = {
  qa_retry_exhausted: '单镜重试次数用尽',
  episode_retry_exhausted: '整集重试次数用尽',
  image_qa_spec_failed: '图像规格自检未通过',
  qa_failed_manual: '质检判定需人工处理',
};

export interface BlockedReason {
  code: string;
  label: string;
  detail: string;
}

/** 解析 `shot.error` 的 blocked 原因；不是 blocked 原因返回 null */
export function parseBlockedReason(error: unknown): BlockedReason | null {
  const raw = typeof error === 'string' ? error.trim() : '';
  if (!raw) return null;
  const idx = raw.indexOf(':');
  const code = idx > 0 ? raw.slice(0, idx).trim() : '';
  if (!code || !BLOCKED_REASON_LABEL[code]) return null;
  return {
    code,
    label: BLOCKED_REASON_LABEL[code],
    detail: raw.slice(idx + 1).trim(),
  };
}

export function isBlockedShot(shot: Record<string, any> | null | undefined): boolean {
  return String((shot || {}).image_status || '') === 'blocked';
}

export interface ShotCandidate {
  id: number;
  attempt: number;
  status: string;       // selected / superseded / …
  qaStatus: string;
  issues: string[];
  createdAt: string;
  selectedAt: string;
  /** 候选图预览地址；后端未提供按候选取图的端点时为空串，界面显示占位 */
  previewUrl: string;
  /** 是否有可用文件（后端 select 会 422「该候选没有可用文件」） */
  hasFile: boolean;
}

export interface ShotCandidatesView {
  shotId: number;
  imageStatus: string;
  imageAttempt: number;
  episodeRetryCount: number;
  perShotLimit: number;
  perEpisodeLimit: number;
  multiCharacter: boolean;
  error: string;
  actions: string[];
  items: ShotCandidate[];
}

function toNum(v: unknown, d = 0): number {
  const n = Number(v);
  return Number.isFinite(n) ? n : d;
}

/** 解析 GET /api/drama/shots/{id}/candidates 响应 */
export function parseCandidates(raw: any): ShotCandidatesView {
  const r = raw || {};
  const limits = (r.limits && typeof r.limits === 'object') ? r.limits : {};
  const arr = Array.isArray(r.candidates) ? r.candidates : [];
  const items: ShotCandidate[] = arr.map((c: any) => {
    const id = toNum(c?.id, -1);
    if (id < 0) return null;
    const issues = Array.isArray(c?.qa_issues)
      ? c.qa_issues.map((x: any) => (typeof x === 'string' ? x : String(x?.msg || x?.code || ''))).filter(Boolean)
      : [];
    return {
      id,
      attempt: toNum(c?.attempt, 0),
      status: String(c?.status || ''),
      qaStatus: String(c?.qa_status || ''),
      issues,
      createdAt: String(c?.created_at || ''),
      selectedAt: String(c?.selected_at || ''),
      // 只认后端明确给的预览地址；path/key 是服务端本地路径/归档键，不能直接当 URL
      previewUrl: typeof c?.preview_url === 'string' ? c.preview_url : '',
      hasFile: !!(c?.path && String(c.path).trim()),
    } as ShotCandidate;
  }).filter((x: ShotCandidate | null): x is ShotCandidate => !!x)
    .sort((a: ShotCandidate, b: ShotCandidate) => a.attempt - b.attempt);

  return {
    shotId: toNum(r.shot_id, -1),
    imageStatus: String(r.image_status || ''),
    imageAttempt: toNum(r.image_attempt, 0),
    episodeRetryCount: toNum(r.episode_quality_retry_count, 0),
    perShotLimit: toNum(limits.per_shot, 0),
    perEpisodeLimit: toNum(limits.per_episode, 0),
    multiCharacter: !!limits.multi_character,
    error: String(r.error || ''),
    actions: Array.isArray(r.actions) ? r.actions.map(String) : [],
    items,
  };
}

/** 重试进度：已用/上限；缺上限时只显示已用 */
export function retryProgress(used: unknown, limit: unknown): { text: string; over: boolean; known: boolean } {
  const u = toNum(used, 0);
  const l = toNum(limit, 0);
  if (l <= 0) return { text: `${u}`, over: false, known: false };
  return { text: `${u}/${l}`, over: u >= l, known: true };
}

/** 默认选中的候选：最新一次成功版（qa_status=pass 或 status=selected），否则最新一版 */
export function defaultCandidateId(items: ShotCandidate[]): number | null {
  if (!items.length) return null;
  const selected = items.find(c => c.status === 'selected');
  if (selected) return selected.id;
  const ok = [...items].reverse().find(c => c.qaStatus === 'pass' || c.qaStatus === 'ok');
  return (ok || items[items.length - 1]).id;
}

/* ============================ 灵感原创风险（W250 / W254） ============================ */

/**
 * originality_status 合法值：unchecked / passed / review / blocked / unknown。
 * 没有 high 这个值——high 结论落成 blocked。
 *
 * R13 语义修正：`passed` 只是「机器在检索结果里没找到重合证据」，**不是**「确认原创 / 安全」。
 * 后端回放：15 条已知照搬里 11 条会被判成 passed。所以：
 * - 文案是「未发现重合」，不是「通过」；
 * - 不用绿色（绿色 = 安全信号，这里给不了这个保证），用中性灰蓝 `neutral`；
 * - 必须带 tooltip 说明机器只比对了检索结果。
 * 五种状态的文案与颜色两两不同（unknown=muted 灰、unchecked=idle 更暗的灰）。
 */
export const ORIGINALITY_META: Record<string, { label: string; tone: Tone }> = {
  blocked: { label: '原创风险', tone: 'bad' },
  review: { label: '需人工确认', tone: 'warn' },
  unknown: { label: '未完成检查', tone: 'muted' },
  unchecked: { label: '未检查', tone: 'idle' },
  passed: { label: '已查·未发现重合', tone: 'neutral' },
};

/** passed 徽标的 tooltip：机器只比对了检索结果，不能当原创证明 */
export const PASSED_TOOLTIP = '机器仅在检索结果中比对，未发现重合不代表内容原创；正式使用前建议人工确认。';

export function originalityMeta(status: unknown): { label: string; tone: Tone; known: boolean } {
  const key = String(status ?? '').trim();
  const hit = ORIGINALITY_META[key];
  if (hit) return { ...hit, known: true };
  // 未知取值：原样显示并标注，不臆测成「未发现重合」
  return { label: key ? `${key}（unknown）` : '未知', tone: 'muted', known: false };
}

/** blocked / unknown 禁止建项目；review 需二次确认；passed / unchecked 可直接建 */
export function canCreateFromOriginality(status: unknown): boolean {
  const key = String(status ?? '').trim();
  return key !== 'blocked' && key !== 'unknown';
}

export function needsOriginalityConfirm(status: unknown): boolean {
  return String(status ?? '').trim() === 'review';
}

export const ORIGINALITY_BLOCK_TIP = '项目已因原创风险阻止创建';

export function reviewConfirmText(): string {
  return '该条目需人工确认原创风险，仍要创建？';
}

/** 409 兜底：解析后端错误体（detail 里带 code / originality_status / risk_level） */
export function parseOriginalityError(body: any): {
  blocked: boolean; code: string; reason: string; status: string; riskLevel: string;
} {
  if (!body || typeof body !== 'object') {
    return { blocked: false, code: '', reason: '', status: '', riskLevel: '' };
  }
  const nested = (body.detail && typeof body.detail === 'object') ? body.detail : null;
  const payload = nested || body;
  const code = String(payload.code || body.code || '');
  const isOriginality = code.startsWith('ITEM_ORIGINALITY')
    || code === 'ORIGINALITY_UNKNOWN'
    || code === 'ITEM_DUPLICATE';
  return {
    blocked: isOriginality,
    code,
    reason: String((typeof body.detail === 'string' ? body.detail : '') || payload.detail || ''),
    status: String(payload.originality_status || ''),
    riskLevel: String(payload.risk_level || ''),
  };
}

/** 重复项标记：与 #N 重复（N = canonical 条目 id） */
export function duplicateLabel(item: Record<string, any> | null | undefined): string {
  const id = (item || {}).duplicate_of_id;
  return id == null || id === '' ? '' : `与 #${id} 重复`;
}

/** 拆成 canonical 与被合并的重复项 */
export function splitDuplicates<T extends Record<string, any>>(
  items: T[] | null | undefined,
): { canonical: T[]; duplicates: T[] } {
  const arr = Array.isArray(items) ? items : [];
  return {
    canonical: arr.filter(i => i?.duplicate_of_id == null || i?.duplicate_of_id === ''),
    duplicates: arr.filter(i => i?.duplicate_of_id != null && i?.duplicate_of_id !== ''),
  };
}

/** 风险详情：后端返回什么显示什么；没有证据时提示未执行外部检索 */
export interface OriginalityDetail {
  present: boolean;
  status: string;
  riskLevel: string;
  score: string;
  model: string;
  promptVersion: string;
  checkedAt: string;
  error: string;
  elements: Record<string, any>;
  queries: any[];
  hits: any[];
  hasEvidence: boolean;
  /** W295：证据构成 `{fulltext: N, snippet: M}`；后端给不出时为 null（不要假装有） */
  evidenceBasis: { fulltext: number; snippet: number } | null;
}

export function parseOriginalityDetail(raw: any): OriginalityDetail {
  const o = (raw && typeof raw === 'object') ? raw : null;
  const elements = (o?.elements && typeof o.elements === 'object') ? o.elements : {};
  const queries = Array.isArray(o?.queries) ? o.queries : [];
  const hits = Array.isArray(o?.hits) ? o.hits : [];
  const score = o?.score;
  const eb = (o?.evidence_basis && typeof o.evidence_basis === 'object') ? o.evidence_basis : null;
  return {
    present: !!o,
    status: String(o?.status || ''),
    riskLevel: String(o?.risk_level || ''),
    score: score == null ? '' : String(score),
    model: String(o?.model || ''),
    promptVersion: String(o?.prompt_version || ''),
    checkedAt: String(o?.checked_at || ''),
    error: String(o?.error || ''),
    elements, queries, hits,
    hasEvidence: hits.length > 0 || queries.length > 0 || Object.keys(elements).length > 0,
    evidenceBasis: eb
      ? { fulltext: Math.max(0, Math.round(Number(eb.fulltext) || 0)), snippet: Math.max(0, Math.round(Number(eb.snippet) || 0)) }
      : null,
  };
}

/**
 * R13 / R14：风险抽屉里的覆盖范围说明 —— 本次检查覆盖了什么、没覆盖什么。
 * 只说后端给得出的：检索式条数、命中 URL 数、`evidence_basis`（W295）。
 * `evidence_basis` 为 null 时显示「未提供」，不编造。
 */
export function originalityCoverage(d: OriginalityDetail): string {
  const basis = d.evidenceBasis
    ? `正文 ${d.evidenceBasis.fulltext} 篇 · 摘要 ${d.evidenceBasis.snippet} 条`
    : '未提供';
  const parts = [
    `检索 ${d.queries.length} 次`,
    `比对 ${d.hits.length} 个 URL`,
    `判定依据：${basis}`,
  ];
  return `覆盖范围：${parts.join(' · ')}。未覆盖：检索库之外的内容。`;
}

/* ---------- W254 R1：创建门禁 / 命中要素与检索式格式化 / 徽标不换行 ---------- */

/**
 * 命中要素键 → 中文标签；未知键原样显示键名（不加引号、不加花括号）。
 * - 真实后端键（`originality.py` 的 `OriginalityElements`）：
 *   title_core / protagonist_identity / core_conflict / world_rule / key_prop / unique_combination / proper_nouns / era
 * - 旧键（库里已有的历史证据行）保留兼容：
 *   costume / setting / identity / desire / conflict / prop / combo
 */
export const ORIGINALITY_ELEMENT_LABEL: Record<string, string> = {
  // 真实后端键
  title_core: '标题内核', protagonist_identity: '主角身份', core_conflict: '核心冲突',
  world_rule: '世界规则', key_prop: '关键道具', unique_combination: '独特组合',
  proper_nouns: '专有名词', era: '时代背景',
  // 旧键（历史证据行）
  costume: '服化', setting: '场景', identity: '身份', desire: '欲望', conflict: '冲突',
  prop: '道具', combo: '独特组合',
};

const COMPLEX_TEXT = '（结构复杂，无法展开）';
/** 值为空 / 空数组 / 空对象 / 纯空白时的占位，绝不出现「键：」后面空白 */
export const EMPTY_VALUE_TEXT = '（未提供）';
/** 没有任何检索式时抽屉里要说清楚（人工标记本来就没跑检索），不能让「检索式」区块凭空消失 */
export const NO_QUERIES_TEXT = '未执行外部检索：本次检查没有检索式';

function isPlain(v: unknown): boolean {
  return v == null || typeof v === 'string' || typeof v === 'number' || typeof v === 'boolean';
}

/** 标量 → 文本；空值与纯空白统一成「（未提供）」 */
function plainText(v: unknown): string {
  const s = String(v ?? '').trim();
  return s ? s : EMPTY_VALUE_TEXT;
}

/** 一层展开：对象/数组里只展开一层，仍嵌套就返回「（结构复杂，无法展开）」；空值给占位 */
function oneLevelText(v: unknown): string {
  if (isPlain(v)) return plainText(v);
  if (Array.isArray(v)) {
    if (v.length === 0) return EMPTY_VALUE_TEXT;
    if (v.every(isPlain)) return v.map(plainText).join('、');
    return COMPLEX_TEXT;
  }
  if (typeof v === 'object') {
    const entries = Object.entries(v as Record<string, unknown>);
    if (entries.length === 0) return EMPTY_VALUE_TEXT;
    if (entries.every(([, val]) => isPlain(val))) {
      return entries.map(([k, val]) => `${ORIGINALITY_ELEMENT_LABEL[k] || k}：${plainText(val)}`).join('；');
    }
    return COMPLEX_TEXT;
  }
  return COMPLEX_TEXT;
}

export interface ElementLine { label: string; value: string }

/** 命中要素 → 中文标签键值列表（每行一条，值走正常文本） */
export function formatElements(elements: Record<string, any> | null | undefined): ElementLine[] {
  const obj = (elements && typeof elements === 'object' && !Array.isArray(elements)) ? elements : {};
  return Object.entries(obj).map(([k, v]) => ({
    label: ORIGINALITY_ELEMENT_LABEL[k] || k,
    value: oneLevelText(v),
  }));
}

/* ---------- W337：候选作品判定 / 同名信号 / 检查诊断 ---------- */

/** 后端 originality.py 的要素码 → 中文名（E2 已被后端移除，历史数据里可能出现，原样回退） */
export const HIT_ELEMENT_LABEL: Record<string, string> = {
  E1: '身份/主角设定',
  E3: '核心冲突',
  E4: '世界规则/金手指',
  E5: '关键道具',
  E6: '独特组合',
};

export function hitElementLabel(code: unknown): string {
  const raw = String(code ?? '').trim();
  const upper = raw.toUpperCase();
  return HIT_ELEMENT_LABEL[upper] || ORIGINALITY_ELEMENT_LABEL[raw] || raw;
}

/** 单个候选的机器判定（low/medium/high）；未知值原样显示，不猜 */
export const HIT_RISK_LABEL: Record<string, string> = {
  low: '未发现实质重合',
  medium: '需人工确认',
  high: '有实质性重合',
};

export function hitRiskLabel(risk: unknown): string {
  const key = String(risk ?? '').trim().toLowerCase();
  if (!key) return '未提供';
  return HIT_RISK_LABEL[key] || String(risk).trim();
}

export interface HitElementEvidence { label: string; quote: string }

export interface OriginalityHitView {
  title: string;
  platform: string;
  url: string;
  risk: string;
  riskLabel: string;
  /** matched_elements 的中文标签（没有引文时也能看出命中了哪个要素） */
  matchedElements: string[];
  /** evidence[].element + evidence[].quote（逐字引文） */
  elementEvidence: HitElementEvidence[];
  /** 历史证据行只有 quote / our_quote / their_quote，兼容显示 */
  legacyQuotes: { our: string; their: string; quote: string };
  hasElementEvidence: boolean;
  /** 后端 W336：同名作品信号（结构化；老证据靠 collision_kind 也认） */
  titleCollision: boolean;
  collisionTitle: string;
  collisionKind: string;
}

export function parseOriginalityHit(hit: unknown): OriginalityHitView {
  const raw = (hit && typeof hit === 'object' ? hit : {}) as Record<string, any>;
  const matched = Array.isArray(raw.matched_elements)
    ? raw.matched_elements.map((c: any) => hitElementLabel(c)).filter(Boolean)
    : [];
  const evidence = Array.isArray(raw.evidence)
    ? raw.evidence
      .filter((e: any) => e && typeof e === 'object')
      .map((e: any) => ({ label: hitElementLabel(e.element), quote: String(e.quote ?? '').trim() }))
      .filter((e: HitElementEvidence) => !!e.quote)
    : [];
  const kind = String(raw.collision_kind ?? '').trim();
  return {
    title: String(raw.title ?? raw.name ?? '').trim() || '（无标题）',
    platform: String(raw.platform ?? raw.source ?? '').trim() || '—',
    url: typeof raw.url === 'string' ? raw.url : '',
    risk: String(raw.risk ?? '').trim(),
    riskLabel: hitRiskLabel(raw.risk),
    matchedElements: matched,
    elementEvidence: evidence,
    legacyQuotes: {
      our: typeof raw.our_quote === 'string' ? raw.our_quote : '',
      their: typeof raw.their_quote === 'string' ? raw.their_quote : '',
      quote: typeof raw.quote === 'string' ? raw.quote : '',
    },
    // 字段不存在就不算同名（防御式：后端未上线时不该凭空显示标签）
    hasElementEvidence: matched.length > 0 || evidence.length > 0,
    titleCollision: raw.title_collision === true || kind !== '',
    collisionTitle: String(raw.collision_title ?? '').trim(),
    collisionKind: kind,
  };
}

export interface OriginalityHitsView {
  views: OriginalityHitView[];
  total: number;
  withEvidence: number;
  collisions: OriginalityHitView[];
}

export function summarizeHits(hits: unknown): OriginalityHitsView {
  const arr = Array.isArray(hits) ? hits : [];
  const views = arr.map(parseOriginalityHit);
  return {
    views,
    total: views.length,
    withEvidence: views.filter(v => v.hasElementEvidence).length,
    collisions: views.filter(v => v.titleCollision),
  };
}

export const CANDIDATES_HEADING = '检索到的候选作品';
export const OUR_ELEMENTS_HEADING = '我方要素（判定依据）';
export const NO_ELEMENT_EVIDENCE_TEXT = '无要素证据';
export const NO_ELEMENT_EVIDENCE_HINT = '检索到了这条候选，但没有逐字重合证据支持';
export const CHECK_DIAGNOSIS_HEADING = '检查诊断';
export const FAILURE_REASON_HEADING = '失败原因';

/** 列表上方汇总：检测到 N 条同名作品：平台《标题》 */
export const COLLISION_PREVIEW = 3;

/**
 * W339：汇总行只用结构化 `collision_title` + `platform`，不用候选的完整标题。
 * 例：检测到 1 条同名作品：剑骨焚天（www.lanrentingshu.com）
 * 超过 3 条逐条列前 3，后接「等 N 条」。
 */
export function collisionSummaryText(view: OriginalityHitsView): string {
  const n = view.collisions.length;
  if (!n) return '';
  const shown = view.collisions.slice(0, COLLISION_PREVIEW)
    .map(c => `${c.collisionTitle || c.title}（${c.platform}）`)
    .join('、');
  const tail = n > COLLISION_PREVIEW ? ` 等 ${n} 条` : '';
  return `检测到 ${n} 条同名作品：${shown}${tail}`;
}

export interface CheckDiagnosis { heading: string; tone: 'error' | 'neutral'; text: string }

/**
 * `error` 字段的显示口径（W337）：
 * - status=unknown 才叫「失败原因」（红），原文显示；
 * - 其它状态改叫「检查诊断」（中性），把后端机器串翻成人话；
 * - 认不出的片段原样保留，不丢信息、不藏。
 */
export function parseCheckDiagnosis(raw: unknown, status: unknown): CheckDiagnosis {
  const text = String(raw ?? '').trim();
  const failed = String(status ?? '').trim() === 'unknown';
  if (!text) return { heading: failed ? FAILURE_REASON_HEADING : CHECK_DIAGNOSIS_HEADING, tone: failed ? 'error' : 'neutral', text: '' };
  if (failed) return { heading: FAILURE_REASON_HEADING, tone: 'error', text };

  const parts: string[] = [];
  let rest = text;
  const take = (re: RegExp, render: (m: RegExpMatchArray) => string) => {
    const m = rest.match(re);
    if (!m) return;
    parts.push(render(m));
    rest = rest.replace(m[0], ' ');
  };

  take(/title_collision:([^\s;；，,]+)/, m => {
    const platforms = String(m[1] || '').split('/').filter(Boolean).join(' / ');
    return platforms ? `检测到同名作品（平台：${platforms}）` : '检测到同名作品';
  });
  take(/evidence=fulltext:(\d+)\/snippet:(\d+)/, m => `证据构成：正文 ${m[1]} 篇 / 摘要 ${m[2]} 条`);
  take(/insufficient_candidates:(\d+)\/(\d+)/, m => `候选不足：可用 ${m[1]} / 共 ${m[2]} 条`);
  take(/zero_result_queries=(\d+)\/(\d+)/, m => `无结果的检索式 ${m[1]}/${m[2]} 条`);
  if (/judge_inconsistent/.test(rest)) {
    parts.push('两次判定结果不一致');
    rest = rest.replace(/judge_inconsistent/g, ' ');
  }
  const leftover = rest.replace(/[;；,，]+/g, ' ').replace(/\s+/g, ' ').trim();
  if (leftover) parts.push(leftover);
  return { heading: CHECK_DIAGNOSIS_HEADING, tone: 'neutral', text: parts.join('；') };
}

/** 检索式 → 每条一行纯文本（去掉方括号与引号）；空条目直接丢掉 */
export interface QueryLine {
  /** 主行：真实检索词（对象形态优先 query / text） */
  text: string;
  /** 变体行文案（无 search_terms 时为空串） */
  variants: string;
}

/** 变体最多列 3 条；更多用「（含 …）」收口，避免一整屏的检索词 */
export const QUERY_VARIANT_PREVIEW = 3;

export function queryVariantText(terms: unknown): string {
  const list = Array.isArray(terms)
    ? terms.map(t => String(t ?? '').trim()).filter(Boolean)
    : [];
  if (!list.length) return '';
  const head = list.slice(0, QUERY_VARIANT_PREVIEW).join(' ｜ ');
  return list.length > QUERY_VARIANT_PREVIEW
    ? `另发 ${list.length} 条变体（含 ${head}）`
    : `另发 ${list.length} 条变体：${head}`;
}

/**
 * W339：真实后端 `queries_json` 每行是对象
 * `{query, search_terms[], layer, latency_ms, result_count, ...}`。
 * 旧数据是纯字符串数组，两种都要能渲染。
 */
export function formatQueryItems(queries: any): QueryLine[] {
  const arr = Array.isArray(queries) ? queries : (queries == null ? [] : [queries]);
  const out: QueryLine[] = [];
  for (const q of arr) {
    if (q && typeof q === 'object' && !Array.isArray(q)) {
      const obj = q as Record<string, any>;
      // 只认「检索词」语义的字段；layer/ok 这类元数据不能当检索词显示
      const main = [obj.query, obj.text, obj.q, obj.query_text]
        .map(v => String(v ?? '').trim()).find(Boolean)
        || oneLevelText(q);
      const text = String(main ?? '').trim();
      if (!text || text === EMPTY_VALUE_TEXT) continue;
      out.push({ text, variants: queryVariantText(obj.search_terms) });
      continue;
    }
    const text = oneLevelText(q);
    if (!text || text === EMPTY_VALUE_TEXT) continue;
    out.push({ text, variants: '' });
  }
  return out;
}

/** 兼容旧调用：只要主行文本 */
export function formatQueries(queries: any): string[] {
  return formatQueryItems(queries).map(q => q.text);
}

/**
 * 创建门禁（两类按钮一致）：
 * blocked / unknown / unchecked → 禁用，提示一致；
 * review → 禁用，提示「确认入口待后端上线」（不弹注定失败的确认框）；
 * passed → 可用。
 */
export function createGate(status: unknown): { disabled: boolean; tip: string } {
  const key = String(status ?? '').trim();
  if (key === 'passed') return { disabled: false, tip: '' };
  // unchecked = 没查过，不是有问题：闸门只在建项目那一刻跑，点创建时当场查。
  // 每天新生成的灵感必然是 unchecked，禁掉等于主线堵死，所以放开并说明后果。
  if (key === 'unchecked') {
    return { disabled: false, tip: '首次创建时会自动做原创检查，发现风险将被拦截' };
  }
  if (key === 'blocked') return { disabled: true, tip: '项目已因原创风险阻止创建' };
  if (key === 'unknown') return { disabled: true, tip: '原创检查未能完成，请先重跑检查' };
  if (key === 'review') {
    // W266：force 已上线，review 可点，但必须走原位确认区（必填理由）
    return { disabled: false, tip: '该条目被判为需人工确认原创风险' };
  }
  // 其它未知取值：fail-closed
  return { disabled: true, tip: '项目已因原创风险阻止创建' };
}

/* ---------- W284：两条创建路径平级（按钮同一样式）+ 评分卡标注 ---------- */

/**
 * 创建按钮的类名：只取决于「是否已创建」和「是否吸底紧凑」，与小说 / 漫剧无关。
 * 两条创建路径是平级的 —— 同状态下两个按钮必须同一样式（同高同宽，禁用态也一致），
 * 不用主 / 次按钮层级区分它们。已创建的那个是「查看已有项目」，保持 ghost。
 */
export function createActionClass(created: boolean, compact: boolean): string {
  const width = compact ? 'flex-1 min-w-0 !py-1.5 !px-2 text-[12px]' : 'w-full';
  return `${created ? 'btn-ghost' : 'btn-primary'} ${width}`;
}

/* ---------- W297 R15：确认区两个按钮等宽 + 展开时不推动其它按钮 ---------- */

/**
 * 确认区按钮行的类名：等宽栅格，列数按容器宽度自适应。
 * 不用 flex + flex-1：百分比 flex-basis 遇到子元素 width:100% 时会被浏览器算歪（实测 132 / 158）。
 * R16：提交按钮文案带上类型后要 7 个字（约 108px），窄栏放不下两列；用 auto-fit + minmax(112px, 1fr)
 * —— 容器够宽就两列等宽，不够就上下各占满一行（仍然等宽），不会把文字挤成两行。
 */
export const CONFIRM_ACTIONS_ROW_CLASS = 'grid grid-cols-[repeat(auto-fit,minmax(112px,1fr))] gap-2';

/**
 * 确认区两个按钮（确认并创建 / 取消）的类名：尺寸类逐个相同，只有颜色层不同。
 * 两个都 w-full，宽度完全由栅格轨道决定 —— 同宽同高，与文字长短无关。
 */
export function confirmActionClass(kind: 'submit' | 'cancel'): string {
  return `${kind === 'submit' ? 'btn-primary' : 'btn-ghost'} !py-1.5 !px-3 text-[12px] w-full`;
}

/** R16：确认区提交按钮文案随目标类型切换（创建中统一显示「创建中…」） */
export function confirmSubmitText(target: 'novel' | 'drama', busy: boolean): string {
  if (busy) return '创建中…';
  return target === 'novel' ? '确认并创建小说' : '确认并创建漫剧';
}

/** R16：确认区标题下方的小字——说清这次确认会建什么 */
export function confirmTargetHint(target: 'novel' | 'drama'): string {
  return target === 'novel' ? '将创建：小说项目' : '将创建：漫剧草稿';
}

/** 评分卡标注：四项分数都是模型判断（后端 prompts.py 让 LLM 打分），不是统计口径 */
export const SCORE_MODEL_NOTE = '以上为模型判断，非统计口径';
/** 供给缺口说明：真正的供给量统计尚未上线 */
export const SCORE_GAP_TIP = '当前是模型估计，真正的供给量统计尚未上线。';

/* ---------- W290：unknown / unchecked 显式重查（重新检查入口） ---------- */

/**
 * 只有 unknown / unchecked 可以重查；blocked / review 走人工确认那条路，不显示入口。
 * 后端 `POST /api/inspirations/{id}/originality/recheck` 也是这个口径（其余一律 409）。
 */
export function canRecheck(status: unknown): boolean {
  const key = String(status ?? '').trim();
  return key === 'unknown' || key === 'unchecked';
}

export const RECHECK_BUTTON_TEXT = '重新检查';
export const RECHECK_RUNNING_TEXT = '检查中…';
export const RECHECK_FAILED_TEXT = '检查失败，请重试';
/**
 * W291：客户端超时提示。不能说「失败」——后端可能真的跑完并落库了；
 * 也不自动重试（避免重复触发检索、重复烧钱），用户再点会如实拿到 409 IN_PROGRESS 或 429。
 */
export const RECHECK_TIMEOUT_TEXT = '检查超时，可能仍在后台运行，稍后可刷新查看结果';
/** unknown 抽屉里的白话解释（error 原文照常显示，不许藏） */
export const RECHECK_UNKNOWN_HINT = '检索结果不足，无法判断，可重新检查';

/** 409 的 code → 中文（就地提示，不弹窗） */
export function recheckErrorText(body: any): { hit: boolean; code: string; text: string } {
  const nested = (body?.detail && typeof body.detail === 'object') ? body.detail : null;
  const code = String(nested?.code || body?.code || '');
  const reason = String(nested?.reason || '');
  if (code === 'ORIGINALITY_RECHECK_NOT_ALLOWED') {
    return {
      hit: true, code,
      text: reason === 'manual_evidence' ? '该条目已有人工原创结论，机器不能覆盖' : '当前结论不允许重新检查',
    };
  }
  if (code === 'ORIGINALITY_RECHECK_IN_PROGRESS') {
    return { hit: true, code, text: '检查正在进行中，请稍候' };
  }
  if (code === 'ITEM_DUPLICATE') {
    return { hit: true, code, text: '这是重复条目，请到原条目上检查' };
  }
  return { hit: false, code, text: '' };
}

/** 429 的等待秒数：优先读 `Retry-After` 头（api 层已解析成 retryAfter），其次错误体里的 retry_after_seconds */
export function recheckRetrySeconds(err: { retryAfter?: number | null; body?: any } | null | undefined): number | null {
  const h = Number(err?.retryAfter);
  if (Number.isFinite(h) && h > 0) return Math.ceil(h);
  const b = Number(err?.body?.detail?.retry_after_seconds ?? err?.body?.retry_after_seconds);
  if (Number.isFinite(b) && b > 0) return Math.ceil(b);
  return null;
}

/** 429 提示：必须把秒数读出来 */
export function recheckRetryText(seconds: number): string {
  return `请 ${Math.max(1, Math.ceil(Number(seconds) || 0))} 秒后再试`;
}

/* ---------- W266：review 人工确认（原位确认区 + 必填理由） ---------- */

export const FORCE_REASON_MAX = 200;

/** 原位确认区标题与说明 */
export const REVIEW_CONFIRM_TITLE = '该条目被判为需人工确认原创风险';
export const REVIEW_CONFIRM_DESC = '系统检索到相似要素，但不能确定是否构成抄袭。请写明你判断可以继续的理由，确认后才会创建项目。';
export const REVIEW_REASON_PLACEHOLDER = '例如：已人工核对，仅共享母题，人物与冲突不同';

/** 理由校验：空/全空白不可提交；超长不可提交；返回剩余字数 */
export function forceReasonCheck(raw: unknown): {
  ok: boolean; reason: string; remaining: number; error: string;
} {
  const reason = String(raw ?? '').trim();
  const remaining = FORCE_REASON_MAX - reason.length;
  if (!reason) {
    return { ok: false, reason, remaining: FORCE_REASON_MAX, error: '请填写理由：为什么判断可以继续' };
  }
  if (reason.length > FORCE_REASON_MAX) {
    return { ok: false, reason, remaining, error: `理由超长 ${reason.length - FORCE_REASON_MAX} 字（上限 ${FORCE_REASON_MAX}）` };
  }
  return { ok: true, reason, remaining, error: '' };
}

/** 后端 422 的 force 理由错误 → 中文 */
export function forceReasonErrorText(body: any): { hit: boolean; code: string; text: string } {
  const nested = (body?.detail && typeof body.detail === 'object') ? body.detail : null;
  const code = String(nested?.code || body?.code || '');
  if (code === 'ORIGINALITY_FORCE_REASON_REQUIRED') {
    return { hit: true, code, text: '必须填写人工确认理由' };
  }
  if (code === 'ORIGINALITY_FORCE_REASON_TOO_LONG') {
    return { hit: true, code, text: `理由超过 ${FORCE_REASON_MAX} 字上限` };
  }
  return { hit: false, code, text: '' };
}

/* ---------- W296 R14：机器未发现重合 → 必须人工确认 ---------- */

/**
 * 确认区是否要显示：只认后端给的 `needs_human_confirm === true`，不再用 `status === 'review'` 猜。
 * 后端口径（W295）：review 恒 true；机器判的 passed 也 true；人工判的 passed 为 false；
 * blocked / unknown / unchecked 为 false。
 */
export function needsHumanConfirm(item: { needs_human_confirm?: unknown } | null | undefined): boolean {
  return !!item && (item as any).needs_human_confirm === true;
}

/** 确认区文案来源：review（判为需人工确认）/ machine_passed（机器未发现重合） */
export type ConfirmKind = 'review' | 'machine_passed';
export function confirmKindOf(status: unknown): ConfirmKind {
  return String(status ?? '').trim() === 'review' ? 'review' : 'machine_passed';
}

/** 机器 passed 的确认区文案：必须点出「不等于原创」 */
export const MACHINE_PASSED_CONFIRM_TITLE = '机器未发现重合，但这不等于确认原创，请人工确认后再创建';
export const MACHINE_PASSED_CONFIRM_DESC = '机器只在检索结果里比对过，没找到重合不等于内容原创。请写明你已人工核对、可以继续创建的理由，确认后才会创建项目。';
/** 409 新 code：本地 needs_human_confirm 是旧数据 / 缓存时，后端兜底拦下 */
export const CONFIRM_REQUIRED_CODE = 'ITEM_ORIGINALITY_CONFIRM_REQUIRED';
export const CONFIRM_REQUIRED_HINT = '请确认后再创建';

/* ---------- W270 R5：理由提示不先骂人 + 409 之后同步后端落库的真实状态 ---------- */

/**
 * 理由提示三态：
 * - none  理由合格：不显示任何提示；
 * - hint  初始/未触碰：同一句文案用灰色（不是错误）；
 * - error 用户点过一次「确认并创建」或输入框失焦且为空之后：才转红。
 */
export type ReasonHintState = 'none' | 'hint' | 'error';
export function reasonHintState(ok: boolean, touched: boolean): ReasonHintState {
  if (ok) return 'none';
  return touched ? 'error' : 'hint';
}

/**
 * 这些 409 code 说明后端闸门刚跑完并把 originality_status 落库了（`_persist_check` 会写并 commit），
 * 界面必须重新拉详情刷新徽标与门禁，否则会「红条说不行、按钮还亮着」。
 * ITEM_DUPLICATE 不在此列：它在跑检查之前就抛错，不改库里的状态。
 * ITEM_ORIGINALITY_CONFIRM_REQUIRED 也不在此列：它不改库里的状态，只是要人工确认一次。
 */
export const GATE_SYNC_CODES: readonly string[] = [
  'ITEM_ORIGINALITY_HIGH', 'ITEM_ORIGINALITY_REVIEW', 'ORIGINALITY_UNKNOWN',
];
export function shouldSyncAfterGate(code: unknown): boolean {
  return GATE_SYNC_CODES.includes(String(code ?? '').trim());
}

/** 重新拉详情失败：不静默，明说状态可能已变化 */
export const GATE_SYNC_STALE_TIP = '状态可能已变化，请刷新页面';
/** 同步后仍需人工确认：确认区保持，可补更完整的理由重试 */
export const GATE_SYNC_REVIEW_TIP = '当前仍为「需人工确认」，可补充更完整的理由后重试';

/** 同步结果提示：失败必说；仍需人工确认给下一步；其余（blocked / unknown）由徽标与禁用按钮自己说明 */
export function gateSyncNotice(synced: boolean, needsConfirm: boolean): string {
  if (!synced) return GATE_SYNC_STALE_TIP;
  return needsConfirm ? GATE_SYNC_REVIEW_TIP : '';
}

/* ---------- W273：建项目中途失败（后端已回滚）的统一错误体 ---------- */

/**
 * 后端真实形状（W272，`inspiration_routes.py`）：HTTP 500 +
 * `{"detail": {"detail": "创建项目失败，未写入任何数据（可重试）", "code": "PROJECT_CREATE_FAILED"}}`。
 * 这是「闸门已过、写库失败并回滚」，与原创风险完全无关，文案不许混。
 */
export const PROJECT_CREATE_FAILED_CODE = 'PROJECT_CREATE_FAILED';
export const PROJECT_CREATE_FAILED_TEXT = '创建失败，未写入任何数据（已回滚），请重试或联系维护';

/**
 * 建项目失败（非原创闸门）的错误体解析：
 * - `PROJECT_CREATE_FAILED` → hit=true，给固定中文文案；
 * - 其它 code → hit=false，调用方显示「真实 code + 原文原因」，不吞 code、不臆造文案；
 * - 没有 code（如裸字符串 detail 的 409）→ code/reason 为空，调用方按 status 走原有分支。
 */
export function parseCreateFailure(body: any): { hit: boolean; code: string; text: string; reason: string } {
  const nested = (body?.detail && typeof body.detail === 'object') ? body.detail : null;
  const code = String(nested?.code || body?.code || '');
  const reason = String(
    (typeof body?.detail === 'string' ? body.detail : '')
    || (typeof nested?.detail === 'string' ? nested.detail : '')
    || (typeof nested?.message === 'string' ? nested.message : '')
    || ''
  );
  if (code === PROJECT_CREATE_FAILED_CODE) {
    return { hit: true, code, text: PROJECT_CREATE_FAILED_TEXT, reason };
  }
  return { hit: false, code, text: '', reason };
}

/** 徽标类名：必须不换行（文字溢出胶囊是硬缺陷） */
export function originalityChipClass(): string {
  return 'chip !py-0.5 !px-1.5 text-[10.5px] whitespace-nowrap shrink-0';
}

/* ============================ 项目冻结（W246） ============================ */

export interface FrozenState {
  frozen: boolean;
  reason: string;
  at: string;
}

/** 项目对象 → 冻结状态；字段缺失一律视为未冻结（不臆测） */
export function parseFrozen(project: Record<string, any> | null | undefined): FrozenState {
  const p = project || {};
  const at = typeof p.frozen_at === 'string' ? p.frozen_at : '';
  const reason = typeof p.frozen_reason === 'string' ? p.frozen_reason : '';
  return { frozen: !!at, reason, at };
}

/** 顶部红条文案：已冻结：{原因} · 冻结于 {时间}（时间由调用方格式化） */
export function frozenBannerText(f: FrozenState, fmtTime?: (iso: string) => string): string {
  if (!f.frozen) return '';
  const reason = f.reason || '未填写原因';
  const when = f.at ? (fmtTime ? fmtTime(f.at) : f.at) : '未知时间';
  return `已冻结：${reason} · 冻结于 ${when}`;
}

/** 禁用态悬浮提示 */
export const FROZEN_TIP = '项目已冻结，禁止生成';

/** 解冻二次确认文案 */
export function unfreezeConfirmText(reason: string): string {
  return `解冻后项目会恢复计费，所有生成入口重新可用${reason ? `（冻结原因：${reason}）` : ''}。确认解冻？`;
}

/** 错误兜底：解析 PROJECT_FROZEN 错误体 */
export function parseFrozenError(body: any): { frozen: boolean; reason: string } {
  if (!body || typeof body !== 'object') return { frozen: false, reason: '' };
  const nested = (body.detail && typeof body.detail === 'object') ? body.detail : null;
  const code = String(nested?.code || body.code || '');
  if (code !== 'PROJECT_FROZEN') return { frozen: false, reason: '' };
  const msg = (typeof body.detail === 'string' ? body.detail : '') || String(nested?.detail || '');
  return { frozen: true, reason: msg };
}

/**
 * 会产生费用的动作（冻结时禁用）。文本编辑 / 内容版本 / 提示词 / 查看统计不在此列。
 */
export const PAID_ACTIONS = [
  'stage',            // 所有阶段提交（大纲/剧本/设定/分镜图/配音/视频/合成）
  'shot_image',       // 分镜图单张
  'shot_audio',       // 配音单镜
  'shot_video',       // 视频单镜
  'asset_image',      // 资产单张
  'asset_state_image',// 资产状态级
  'download',         // 导出
  'unblock',          // 预算人工放行（会恢复计费）
] as const;
export type PaidAction = typeof PAID_ACTIONS[number];

export function isPaidAction(action: string): action is PaidAction {
  return (PAID_ACTIONS as readonly string[]).includes(action);
}

/** 冻结时该动作是否禁用（未冻结时一切照旧，不新增噪音） */
export function actionDisabled(frozen: boolean, action: string): boolean {
  return frozen && isPaidAction(action);
}

/* ============================ 资产状态（state）级重出图 ============================ */

export interface AssetStateRow {
  id: number;
  key: string;
  label: string;
  version: number;
  hasImage: boolean;
  status: string;
  isDefault: boolean;
}

/** 资产 states 归一化（后端只返回每个 state_key 的当前版本） */
export function assetStateRows(asset: Record<string, any> | null | undefined): AssetStateRow[] {
  const a = asset || {};
  const arr = Array.isArray(a.states) ? a.states : [];
  const defaultId = a.default_state_id != null ? Number(a.default_state_id) : null;
  return arr
    .map((st: any) => {
      const id = Number(st?.id);
      if (!Number.isFinite(id)) return null;
      const key = String(st?.state_key || '');
      return {
        id,
        key,
        label: String(st?.label || key || '默认'),
        version: Number(st?.version) || 1,
        hasImage: !!String(st?.image_path || '').trim(),
        status: String(st?.image_status || ''),
        isDefault: defaultId != null ? id === defaultId : key === 'default',
      } as AssetStateRow;
    })
    .filter((x): x is AssetStateRow => !!x);
}

/** 只有多状态才展开层级；单状态不套多余折叠 */
export function shouldShowStateRows(rows: AssetStateRow[]): boolean {
  return rows.length > 1;
}

/** state 行按钮文案：无图 →「生成这套的图」；有图 →「重新生成这套」 */
export function stateButtonLabel(hasImage: boolean): string {
  return hasImage ? '重新生成这套' : '生成这套的图';
}

/** 资产级按钮：说清它只作用于默认状态 */
export function assetLevelButtonLabel(hasImage: boolean): string {
  return hasImage ? '重新生成默认状态的图' : '生成默认状态的图';
}

/** state 级二次确认文案 */
export function stateConfirmText(label: string): string {
  return `重出「${label}」这一套会消耗积分；只影响这一套，其它状态不动；旧图不会被覆盖（保留为历史版本）。`;
}

export interface StateRowModel {
  label: string;
  disabled: boolean;
  running: boolean;
}

/** state 行按钮状态：running 时禁用并显示「生成中…」 */
export function stateRowModel(hasImage: boolean, busy: boolean): StateRowModel {
  return {
    label: busy ? '生成中…' : stateButtonLabel(hasImage),
    disabled: busy,
    running: busy,
  };
}

/** 解析 state 级重出返回（三态：accepted / running / 4xx+code） */
export function parseStateRegen(resp: any): { status: 'accepted' | 'running'; deduplicated: boolean; version: number | null } {
  const status = String(resp?.status || '') === 'running' ? 'running' : 'accepted';
  const v = Number(resp?.version);
  return {
    status,
    deduplicated: !!resp?.deduplicated,
    version: Number.isFinite(v) ? v : null,
  };
}

/** 错误码 → 中文（后端真实 code） */
export function stateRegenErrorText(body: any, fallback = '提交失败'): string {
  const nested = (body?.detail && typeof body.detail === 'object') ? body.detail : null;
  const code = String(nested?.code || body?.code || '');
  const msg = String((typeof body?.detail === 'string' ? body.detail : '') || nested?.detail || '');
  const map: Record<string, string> = {
    ASSET_STATE_NOT_FOUND: '状态版本不存在或不属于该资产',
    IMAGE_PROVIDER_MISSING: '未配置图片模型，无法出图',
    IMAGE_COST_UNKNOWN: '图片单价未知，已拒绝出图（避免不明扣费）',
    BUDGET_EXCEEDED: '预算不足，已拒绝出图',
  };
  if (code && map[code]) return map[code];
  return msg || fallback;
}

/* ============================ 枚举翻译 / 描述清洗 / 资产名 / 步骤状态 ============================ */

/** 情绪枚举 → 中文（对齐后端 prompts.EMOTION_MAP） */
export const EMOTION_LABEL: Record<string, string> = {
  calm: '平静', happy: '喜悦', sad: '悲伤', angry: '愤怒',
  fearful: '恐惧', surprised: '惊讶', disgusted: '厌恶', tense: '紧张',
};

/** 运镜枚举 → 中文（对齐后端 prompts.CAMERA_MAP） */
export const CAMERA_LABEL: Record<string, string> = {
  static: '固定', push_in: '推近', pull_out: '拉远',
  pan: '横移', tilt: '俯仰', shake: '晃动',
};

function normEnum(raw: unknown): string {
  return String(raw ?? '').trim().toLowerCase().replace(/[\s-]+/g, '_');
}

/** 枚举 → 中文；无法映射时原样显示并标 unknown，不吞掉 */
export function enumLabel(map: Record<string, string>, raw: unknown): { text: string; unknown: boolean } {
  const key = normEnum(raw);
  if (!key) return { text: '—', unknown: false };
  const hit = map[key];
  return hit ? { text: hit, unknown: false } : { text: `${String(raw)}（unknown）`, unknown: true };
}

export function emotionLabel(raw: unknown) { return enumLabel(EMOTION_LABEL, raw); }
export function cameraLabel(raw: unknown) { return enumLabel(CAMERA_LABEL, raw); }

/**
 * 画面描述清洗：把【本场开场镜|0-30秒|中景|旧数据回退…】这类技术标记从正文里摘出来，
 * 单独成标签，正文只留给人读的内容。
 */
export function splitSceneDesc(desc: unknown): { text: string; tags: string[] } {
  const raw = typeof desc === 'string' ? desc : '';
  const tags: string[] = [];
  const text = raw.replace(/【[^】]*】/g, (m) => {
    const inner = m.slice(1, -1);
    for (const part of inner.split('|')) {
      const t = part.trim();
      if (t) tags.push(t);
    }
    return '';
  }).replace(/\s{2,}/g, ' ').trim();
  return { text, tags };
}

/** 资产引用 → 显示名；找不到时显示「未选」或原始 ID */
export function assetRefLabel(
  assets: Record<string, any>[] | null | undefined,
  id: unknown,
): { text: string; known: boolean; empty: boolean } {
  const raw = String(id ?? '').trim();
  if (!raw || raw === '0') return { text: '未选', known: false, empty: true };
  const hit = (assets || []).find(a => String(a?.id) === raw);
  return hit
    ? { text: String(hit.name || `#${raw}`), known: true, empty: false }
    : { text: `#${raw}`, known: false, empty: false };
}

/** 按类型筛可选资产（场景只能选 scene、人物只能选 character） */
export function assetOptions(
  assets: Record<string, any>[] | null | undefined,
  kind: string,
): { id: number; name: string }[] {
  return (assets || [])
    .filter(a => String(a?.kind || '') === kind)
    .map(a => ({ id: Number(a.id), name: String(a.name || `#${a.id}`) }));
}

/** lines 字段规范化：去空行、去首尾空白、去重；返回重复条数供提示 */
export function normalizeLines(rows: string[] | null | undefined): { items: string[]; duplicates: number } {
  const seen = new Set<string>();
  const items: string[] = [];
  let duplicates = 0;
  for (const r of rows || []) {
    const t = String(r ?? '').trim();
    if (!t) continue;
    if (seen.has(t)) { duplicates += 1; continue; }
    seen.add(t); items.push(t);
  }
  return { items, duplicates };
}

/** 字段框自适应行数：min 1–2 行、max 约 10 行，超出滚动 */
export function autoRows(text: unknown, min = 2, max = 10, charsPerLine = 42): number {
  const t = typeof text === 'string' ? text : '';
  if (!t) return min;
  const lines = t.split('\n').reduce((n, line) => n + Math.max(1, Math.ceil(line.length / charsPerLine)), 0);
  return Math.max(min, Math.min(max, lines));
}

/** 步骤条状态文案：能表达真实状态 + 悬浮提示「缺什么才能进入下一步」 */
export function stepStatusText(stage: string, ctx: {
  hasOutline: boolean;
  assetsCount: number;
  imagedCount: number;
  shotsCount: number;
  shotsImaged: number;
  voicedCount: number;
  videoActive: boolean;
}): { label: string; hint: string } {
  switch (stage) {
    case 'outline':
      return ctx.hasOutline
        ? { label: '已完成', hint: '大纲与设定已生成' }
        : { label: '待生成', hint: '缺：大纲与设定（生成后才能出剧本）' };
    case 'script':
      return ctx.shotsCount > 0
        ? { label: '已完成', hint: `已有 ${ctx.shotsCount} 个镜头` }
        : { label: ctx.hasOutline ? '待生成' : '未开始', hint: ctx.hasOutline ? '缺：本集剧本与分镜' : '先完成大纲与设定' };
    case 'assets':
      if (ctx.assetsCount === 0) return { label: '待生成设定', hint: '缺：角色 / 场景 / 道具设定' };
      return ctx.imagedCount >= ctx.assetsCount
        ? { label: '已完成', hint: `${ctx.assetsCount} 个资产都已出图` }
        : { label: '待出图', hint: `缺：${ctx.assetsCount - ctx.imagedCount} 个资产还没出定妆图` };
    case 'shots':
      if (ctx.shotsCount === 0) return { label: '未开始', hint: '先完成剧本与分镜' };
      return ctx.shotsImaged >= ctx.shotsCount
        ? { label: '已完成', hint: `${ctx.shotsCount} 镜都已出图` }
        : { label: '待出图', hint: `缺：${ctx.shotsCount - ctx.shotsImaged} 镜还没出图` };
    case 'tts':
      return ctx.shotsCount === 0
        ? { label: '未开始', hint: '先完成分镜' }
        : ctx.voicedCount >= ctx.shotsCount
          ? { label: '已完成', hint: `${ctx.shotsCount} 镜都已配音` }
          : { label: '待配音', hint: `缺：${ctx.shotsCount - ctx.voicedCount} 镜还没配音` };
    case 'video':
      if (!ctx.videoActive) return { label: '待配置视频模型', hint: '缺：激活视频模型' };
      return { label: '待生成', hint: '缺：本集视频' };
    default:
      return { label: '待合成', hint: '缺：成片合成' };
  }
}

/* ============================ 质检结果可见 + 人工决定重跑 ============================ */

export type ShotIssueKind = 'scene_l0' | 'scene_l1' | 'image_qa';

export interface ShotIssue {
  kind: ShotIssueKind;
  /** 规则名（scene_gate.rule / image_qa.rule），缺失为空串 */
  rule: string;
  /** 原因原文（scene_gate.msg / image_qa.detail） */
  text: string;
}

export interface ShotQaView {
  /** 是否有任何问题（用于「只看有问题的镜」） */
  hasIssue: boolean;
  sceneL0: number;
  sceneL1: number;
  imageQa: number;
  issues: ShotIssue[];
  /** 发生时间：场景闸门 at / 图像质检 created_at */
  gateAt: string;
  qaAt: string;
  /** 当时的模板版本；字段缺失为「未知」 */
  promptVersion: string;
  /** 后端未透出 image_qa 时为 true（界面标未知，不臆测） */
  unknown: boolean;
  /** 三种稿：本次实际生效 / AI 稿 / 人工稿 */
  effective: string;
  ai: string;
  override: string;
  /** 人工稿是否生效（override 非空） */
  overrideActive: boolean;
  /** 稿来源是否可判定（字段缺失时为未知） */
  promptUnknown: boolean;
}

export function issueChipMeta(kind: ShotIssueKind): { label: string; tone: Tone } {
  if (kind === 'scene_l0') return { label: '场景数据问题 L0', tone: 'bad' };
  if (kind === 'scene_l1') return { label: '场景数据告警 L1', tone: 'warn' };
  return { label: '图像质检告警', tone: 'warn' };
}

/** 解析单镜质检视图；字段缺失一律 unknown，不臆测 */
export function parseShotQa(shot: Record<string, any> | null | undefined): ShotQaView {
  const s = shot || {};
  const qa = (s.image_qa && typeof s.image_qa === 'object') ? s.image_qa : null;
  const gate = (qa && qa.scene_gate && typeof qa.scene_gate === 'object') ? qa.scene_gate : null;
  const issues: ShotIssue[] = [];

  for (const it of (Array.isArray(gate?.issues) ? gate!.issues : [])) {
    const kind = String(it?.kind || '').toUpperCase() === 'L0' ? 'scene_l0' : 'scene_l1';
    issues.push({ kind, rule: pickStr(it?.rule), text: pickStr(it?.msg) || pickStr(it?.detail) });
  }
  const qaIssues = Array.isArray(qa?.issues) ? qa!.issues : [];
  for (const it of qaIssues) {
    issues.push({ kind: 'image_qa', rule: pickStr(it?.rule) || pickStr(it?.code), text: pickStr(it?.detail) || pickStr(it?.msg) });
  }

  const sceneL0 = issues.filter(i => i.kind === 'scene_l0').length;
  const sceneL1 = issues.filter(i => i.kind === 'scene_l1').length;
  const imageQa = issues.filter(i => i.kind === 'image_qa').length;

  const effective = pickStr(s.image_prompt_effective);
  const ai = pickStr(s.image_prompt);
  const override = pickStr(s.image_prompt_override);
  const promptUnknown = !('image_prompt_effective' in s) && !('image_prompt' in s);

  return {
    hasIssue: issues.length > 0,
    sceneL0, sceneL1, imageQa, issues,
    gateAt: pickStr(gate?.at),
    qaAt: pickStr(qa?.created_at),
    promptVersion: pickStr(s.image_prompt_version) || UNKNOWN_LABEL,
    unknown: qa == null,
    effective: effective || ai,
    ai,
    override,
    overrideActive: !!override.trim(),
    promptUnknown,
  };
}

export interface QaSummary {
  total: number;
  withIssue: number;
  sceneL0: number;
  sceneL1: number;
  imageQa: number;
  /** 有镜缺 image_qa 字段（后端未透出） */
  unknownShots: number;
}

/** 本集概览统计：优先用后端 qa-summary，缺失时由分镜本地聚合 */
export function qaSummaryOf(shots: Record<string, any>[] | null | undefined): QaSummary {
  const arr = Array.isArray(shots) ? shots : [];
  const out: QaSummary = { total: arr.length, withIssue: 0, sceneL0: 0, sceneL1: 0, imageQa: 0, unknownShots: 0 };
  for (const s of arr) {
    const v = parseShotQa(s);
    if (v.unknown) out.unknownShots += 1;
    if (v.hasIssue) out.withIssue += 1;
    // 统计口径：按「有该类问题的镜数」计，不是问题条数
    if (v.sceneL0 > 0) out.sceneL0 += 1;
    if (v.sceneL1 > 0) out.sceneL1 += 1;
    if (v.imageQa > 0) out.imageQa += 1;
  }
  return out;
}

/** 解析后端 qa-summary 响应；形状不认时返回 null（调用方回退本地聚合） */
export function parseQaSummary(raw: any): QaSummary | null {
  if (!raw || typeof raw !== 'object') return null;
  const n = (k: string) => { const v = Number(raw[k]); return Number.isFinite(v) ? v : null; };
  const total = n('total') ?? n('shot_count');
  const sceneL0 = n('scene_l0') ?? n('scene_gate_l0');
  const sceneL1 = n('scene_l1') ?? n('scene_gate_l1');
  const imageQa = n('image_qa') ?? n('image_qa_warn');
  const withIssue = n('with_issue') ?? n('issue_shots');
  if (total == null && sceneL0 == null && sceneL1 == null && imageQa == null) return null;
  return {
    total: total ?? 0,
    withIssue: withIssue ?? ((sceneL0 ?? 0) + (sceneL1 ?? 0) + (imageQa ?? 0)),
    sceneL0: sceneL0 ?? 0,
    sceneL1: sceneL1 ?? 0,
    imageQa: imageQa ?? 0,
    unknownShots: n('unknown_shots') ?? 0,
  };
}

/** 只看有问题的镜 */
export function filterIssueShots<T>(
  shots: T[] | null | undefined,
  onlyIssues: boolean,
): T[] {
  const arr = Array.isArray(shots) ? shots : [];
  if (!onlyIssues) return arr;
  return arr.filter(s => parseShotQa(s as any).hasIssue);
}

export type PromptTab = 'effective' | 'ai' | 'override';

/** 提示词页签：默认看「本次实际生效的稿」 */
export function promptTabText(v: ShotQaView, tab: PromptTab): string {
  if (tab === 'ai') return v.ai;
  if (tab === 'override') return v.override;
  return v.effective;
}

export function promptTabLabel(tab: PromptTab): string {
  if (tab === 'ai') return 'AI 稿';
  if (tab === 'override') return '人工稿';
  return '本次生效的稿';
}

/** 单张重出二次确认文案（写明计费 / 用哪份稿 / 不影响其它镜） */
export function shotRegenConfirm(overrideActive: boolean): string {
  return `重出这一镜会消耗积分；用的是当前生效的提示词（${overrideActive ? '人工稿' : 'AI 稿'}）；不影响其它镜。`;
}

/* ============================ 生成 / 重新生成 文案规则 ============================ */

export type GenState = 'none' | 'partial' | 'all';

/** 由「有无产物」标记推出批量状态（空数组按 none） */
export function genStateOf(flags: boolean[]): GenState {
  if (!flags.length) return 'none';
  const has = flags.filter(Boolean).length;
  if (has === 0) return 'none';
  return has === flags.length ? 'all' : 'partial';
}

export interface GenAction {
  label: string;
  confirm: string;
}

/**
 * 单对象动作文案：
 * 无产物 → 「生成 X」+「开始生成…」；有产物 → 「重新生成 X」+「会覆盖现有 X」。
 * overwrite=false 用于「旧产物保留不覆盖」的后端语义（如资产重出图推进新版本）。
 */
export function singleGenAction(
  has: boolean,
  noun: string,
  opts?: { cost?: string; overwrite?: boolean },
): GenAction {
  const cost = opts?.cost ?? '按实际扣费';
  if (!has) {
    return { label: `生成${noun}`, confirm: `开始生成${noun}？会消耗积分（${cost}）。` };
  }
  const effect = opts?.overwrite === false ? `会新出一版${noun}，旧图保留不覆盖` : `会覆盖现有${noun}`;
  return { label: `重新生成${noun}`, confirm: `${effect}。会消耗积分（${cost}）。` };
}

/**
 * 批量动作文案。批量入口通常只能「补缺失」（后端按缺失去跑），
 * 所以 regenAll 只在调用方确认入口真能重出全部时才渲染。
 */
export function batchGenActions(
  state: GenState,
  noun: string,
  opts: { missing: number; total: number; cost?: string },
): { fill: GenAction | null; regenAll: GenAction | null; statusText: string } {
  const cost = opts.cost ?? '按实际扣费';
  const { missing, total } = opts;
  if (state === 'none') {
    return {
      fill: { label: `生成${noun}`, confirm: `开始生成${noun}（共 ${total} 个）？会消耗积分（${cost}）。` },
      regenAll: null,
      statusText: '',
    };
  }
  if (state === 'partial') {
    return {
      fill: {
        label: `生成缺失的${noun}（${missing}/${total}）`,
        confirm: `只补 ${missing} 个还没有的${noun}，已有的不动。会消耗积分（${cost}）。`,
      },
      regenAll: {
        label: `重新生成全部${noun}`,
        confirm: `会覆盖现有 ${total - missing} 个${noun}，并补齐其余 ${missing} 个。会消耗积分（${cost}）。`,
      },
      statusText: `已有 ${total - missing}/${total} 个${noun}`,
    };
  }
  return {
    fill: null,
    regenAll: {
      label: `重新生成全部${noun}`,
      confirm: `会覆盖现有全部 ${total} 个${noun}。会消耗积分（${cost}）。`,
    },
    statusText: `全部 ${total} 个${noun}已就绪`,
  };
}

/* ---------- 原位编辑（DramaInlineContent）纯函数 ---------- */

/** 字数统计（按字符，去掉首尾空白） */
export function countChars(text: unknown): number {
  return typeof text === 'string' ? text.trim().length : 0;
}

/** textarea 行数估算：按内容行数 + 换行折行，最少 min 行，最多 max 行 */
export function estimateRows(text: unknown, min = 3, max = 24, charsPerLine = 42): number {
  const t = typeof text === 'string' ? text : '';
  if (!t) return min;
  const lines = t.split('\n').reduce((n, line) => n + Math.max(1, Math.ceil(line.length / charsPerLine)), 0);
  return Math.max(min, Math.min(max, lines));
}

/** 长正文判定：超过 lines 行视为长文，默认折叠 */
export function isLongContent(text: unknown, lines = 12, charsPerLine = 42): boolean {
  const t = typeof text === 'string' ? text : '';
  if (!t) return false;
  return t.split('\n').reduce((n, line) => n + Math.max(1, Math.ceil(line.length / charsPerLine)), 0) > lines;
}

/** 折叠态的展开文案 */
export function collapseLabel(text: unknown): string {
  return `展开全文（共 ${countChars(text)} 字）`;
}

/** 脏检查：返回发生变化的字段 key（空数组 = 无改动） */
export function changedFields(
  def: ContentTypeDef,
  values: Record<string, string>,
  original: Record<string, string>,
): string[] {
  return def.fields
    .filter(f => (values[f.key] ?? '') !== (original[f.key] ?? ''))
    .map(f => f.key);
}

export interface InlineState {
  version: number | null;
  etag: string;
  source: string;
  locked: boolean;
  updatedAt: string;
}

/** 保存成功后的原地状态更新（不重载整页） */
export function nextInlineState(prev: InlineState, resp: any): InlineState {
  const n = Number(resp?.version);
  return {
    version: Number.isFinite(n) ? n : prev.version,
    etag: String(resp?.etag || prev.etag || ''),
    source: String(resp?.source || 'human'),
    locked: resp?.locked != null ? !!resp.locked : prev.locked,
    updatedAt: String(resp?.created_at || resp?.updated_at || prev.updatedAt || ''),
  };
}

/** 409 冲突条文案与可覆盖性 */
export function conflictBar(c: ContentConflict | null): { text: string; canOverwrite: boolean } {
  if (!c) return { text: '', canOverwrite: false };
  if (c.code === 'CONTENT_LOCKED') {
    return { text: 'AI 已锁定该内容，需人工解锁后才能保存', canOverwrite: false };
  }
  const v = c.currentVersion;
  return {
    text: v != null ? `服务器上的内容已被改过（现有 v${v}）` : '服务器上的内容已被改过',
    canOverwrite: v != null,
  };
}

/** 失效三选一面板模型 */
export function invalidationPanel(inv: InvalidationView | null): {
  visible: boolean;
  title: string;
  episodeIds: string[];
  shotCount: number;
  options: { key: InvalidationDecision; label: string; desc: string }[];
} {
  if (!inv || !inv.pending) {
    return { visible: false, title: '', episodeIds: [], shotCount: 0, options: [] };
  }
  return {
    visible: true,
    title: `内容已更新，下游怎么处理？（受影响 ${inv.episodeCount} 集 · ${inv.shotCount} 个分镜产物）`,
    episodeIds: inv.episodeIds,
    shotCount: inv.shotCount,
    options: INVALIDATION_DECISIONS,
  };
}

/* ============================================================
   W305：成片三态（完备性 × 质量）
   ------------------------------------------------------------
   两层语义必须分开，别把「做坏了」说成「没做完」：
   1. 完备性对账（镜数/文件/字幕/音轨齐不齐）→ 只决定 `incomplete`（未齐件）；
   2. 质量检查（单镜质检、成片后检）→ 只决定 `blocked`（有阻断）。
   真实样本：78 手部崩坏、84 账本缺失 = **有阻断**，不是未齐件（图片/视频/音频全 ready）。
   ============================================================ */

export type QcStatus = 'incomplete' | 'blocked' | 'unknown' | 'pass';

/** 四态 → 中文文案 + 语义色 + 一句话解释（页面直接显示，绝不出现英文枚举） */
export const QC_STATUS_META: Record<QcStatus, { label: string; tone: Tone; hint: string }> = {
  incomplete: { label: '未齐件', tone: 'warn', hint: '未完成（缺件）：必备件不齐，先补齐再谈质量' },
  blocked: { label: '有阻断', tone: 'bad', hint: '质量检查不通过（如画面不合格），不可放行' },
  pass: { label: '通过', tone: 'ok', hint: '无缺件、无阻断' },
  unknown: { label: '未知', tone: 'muted', hint: '质检没跑成或没有报告，不得当成通过' },
};

/** 下载闸门：只有 pass 放行（incomplete / blocked / unknown 一律禁止） */
export const QC_DOWNLOAD_BLOCKED: Record<QcStatus, string> = {
  incomplete: '成片缺件（见下方缺件清单），未通过完备性检查，禁止下载',
  blocked: '质检有阻断（画面不合格等），请先修复后再下载',
  unknown: '没有当前质检报告或质检未得出结论，无法确认成片完整，禁止下载',
  pass: '',
};

export const QC_UNKNOWN_STATUS_TEXT = '后端返回了未登记的三态取值';

export function qcStatusMeta(status?: string | null): {
  key: QcStatus;
  label: string;
  tone: Tone;
  hint: string;
  /** 后端给了未登记的取值（不静默当 pass，也不显示英文） */
  unknownEnum?: string;
} {
  const key = String(status ?? '').trim();
  const hit = QC_STATUS_META[key as QcStatus];
  if (hit) return { key: key as QcStatus, ...hit };
  if (!key) return { key: 'unknown', ...QC_STATUS_META.unknown };
  return { key: 'unknown', ...QC_STATUS_META.unknown, unknownEnum: key, hint: `${QC_UNKNOWN_STATUS_TEXT}（${key}）` };
}

/**
 * 从 `GET /qa-report` 的响应推导三态。
 * 与后端 `qa_gates.overall_status` 同口径：先读 `overall.status`，旧报告退回 `blocking/unknown`；
 * 彻底缺失 → unknown（不得当 pass 放行）。
 */
export function qcStatusOfReport(
  resp: { status?: string; report?: Record<string, any> | null } | null | undefined,
): QcStatus {
  if (!resp || resp.status !== 'ok' || !resp.report) return 'unknown';
  const overall: any = (resp.report as any).overall;
  if (!overall || typeof overall !== 'object') return 'unknown';
  const st = String(overall.status || '');
  if (st === 'incomplete' || st === 'blocked' || st === 'unknown' || st === 'pass') return st;
  // 旧报告（W304 之前）：{blocking, unknown, comparable_ratio}
  if (overall.blocking) return 'blocked';
  if (overall.unknown) return 'unknown';
  if ('blocking' in overall || 'unknown' in overall) return 'pass';
  return 'unknown';
}

/** 三态是否允许下载（只有 pass） */
export function canDownloadByQc(qc: QcStatus): boolean {
  return qc === 'pass';
}

/* ---------------- 缺件清单 ---------------- */

/** 缺件 kind → 中文（后端也会给 label，这里只兜底） */
export const MISSING_KIND_LABEL: Record<string, string> = {
  compose_video: '成片视频',
  subtitles: '字幕',
  shot_parse: '分镜解析结果',
  shot_video: '每镜视频段',
};

/** 缺件 kind → 该去哪一集内阶段补（深链目标） */
export const MISSING_KIND_STAGE: Record<string, EpisodeTabKey | null> = {
  compose_video: 'compose',
  subtitles: 'compose',
  shot_parse: 'shots',
  shot_video: 'video',
};

export interface MissingItem {
  kind: string;
  label: string;
  expected: number | null;
  actual: number | null;
  sourceOfTruth: string;
  message: string;
  level: string;
}

export function parseMissingItems(list: unknown): MissingItem[] {
  const arr = Array.isArray(list) ? list : [];
  return arr
    .filter((x: any) => !!x && typeof x === 'object')
    .map((x: any) => {
      const kind = String(x.kind ?? '').trim();
      return {
        kind,
        label: String(x.label || MISSING_KIND_LABEL[kind] || kind || '未知缺件'),
        expected: Number.isFinite(Number(x.expected)) ? Number(x.expected) : null,
        actual: Number.isFinite(Number(x.actual)) ? Number(x.actual) : null,
        sourceOfTruth: String(x.source_of_truth || ''),
        message: String(x.message || ''),
        level: String(x.level || ''),
      };
    });
}

/** 缺件项的「应有 / 实际」文案（缺数字就明说，不编） */
export function missingCountText(m: MissingItem): string {
  const e = m.expected == null ? '—' : String(m.expected);
  const a = m.actual == null ? '—' : String(m.actual);
  return `应有 ${e} / 实际 ${a}`;
}

/* ---------------- 分镜表对账 ---------------- */

/** 生成时快照里的「应有镜数」；没有快照 → null（不能凭空判） */
export function expectedShotsOf(
  snapshot: { declared_shots?: number | null; expected_shots?: number | null } | null | undefined,
): number | null {
  if (!snapshot || typeof snapshot !== 'object') return null;
  const d = Number(snapshot.declared_shots);
  if (Number.isFinite(d) && d > 0) return Math.floor(d);
  const e = Number(snapshot.expected_shots);
  if (Number.isFinite(e) && e > 0) return Math.floor(e);
  return null;
}

export type ShotParseState =
  /** 真的没生成过（连场次都没有）→ 可以说「还没有分镜，请先生成剧本」 */
  | { kind: 'not_generated' }
  /** 剧本/场次/快照在，但解析出 0 条 → 数据事故，必须报出来 */
  | { kind: 'parsed_zero'; expected: number | null; scenes: number }
  /** 解析不全 → 应有 N / 解析到 M */
  | { kind: 'partial'; expected: number; actual: number; missing: number }
  /** 对齐（含没有快照时无法判定的情况） */
  | { kind: 'ok'; expected: number | null; actual: number };

/**
 * 分镜表对账。关键：**「有剧本但解析出 0 条」不能和「真的没生成」长得一样**。
 * - 有生成时快照声明 N 镜、落库 0 镜 → parsed_zero（后端判 L0）；
 * - 无快照（旧数据）但有分场正文且 0 镜 → parsed_zero（明确的数据事故）；
 * - 都没有 → not_generated。
 */
export function shotParseState(
  shotCount: number,
  snapshot: { declared_shots?: number | null; expected_shots?: number | null } | null | undefined,
  sceneCount: number,
): ShotParseState {
  const actual = Number.isFinite(Number(shotCount)) ? Math.max(0, Math.floor(Number(shotCount))) : 0;
  const scenes = Number.isFinite(Number(sceneCount)) ? Math.max(0, Math.floor(Number(sceneCount))) : 0;
  const expected = expectedShotsOf(snapshot);
  if (actual === 0) {
    if (expected != null && expected > 0) return { kind: 'parsed_zero', expected, scenes };
    if (scenes > 0) return { kind: 'parsed_zero', expected: null, scenes };
    return { kind: 'not_generated' };
  }
  if (expected != null && actual < expected) {
    return { kind: 'partial', expected, actual, missing: expected - actual };
  }
  return { kind: 'ok', expected, actual };
}

/** 解析 0 条的红条文案（区分于「还没有分镜」） */
export function parsedZeroText(state: { expected: number | null; scenes: number }): string {
  if (state.expected != null) {
    return `分镜已生成但解析出 0 条分镜：生成时声明 ${state.expected} 镜，落库 0 镜。请重解析`;
  }
  return `分镜已生成但解析出 0 条分镜：有 ${state.scenes} 场正文，落库 0 镜。请重解析`;
}

/** 对账红条文案（应有 N / 解析到 M） */
export function shotMismatchText(expected: number, actual: number): string {
  return `分镜表对账不一致：应有 ${expected} 镜 / 解析到 ${actual} 镜（缺 ${expected - actual} 镜）`;
}

/* ============================================================
   W308（R17）：终检结果 → 页面三态 + 「历史未检」+ 下载出路
   ------------------------------------------------------------
   数据源是 `GET /episodes/{id}/inspection`（与下载闸门同一个 inspect_episode），
   不是旧的 qa_report：闸门看 items 的逐项 state，看整体 status 会与真实放行结果错位。
   ============================================================ */

/** 终检状态（后端只给这三个） */
export type InspectionStatus = 'blocked' | 'incomplete' | 'pass';

/** 页面三态 + 「历史未检」副态：legacy 时主态仍是 pass（闸门放行），但绝不能说「通过」 */
export interface InspectionView {
  status: InspectionStatus;
  /** 旧片缺报告/清单 → 放行但标「历史未检」 */
  legacy: boolean;
  qc: QcStatus;
  label: string;
  tone: Tone;
  hint: string;
  /** 是否允许下载（与后端 _raise_if_qa_blocked 一致：只有 pass 放行，legacy 也是 pass） */
  canDownload: boolean;
  /** 缺件/无法确认项（不含 defective） */
  blockers: InspectionMissingItem[];
  /** 阻断项（state=defective） */
  defects: InspectionMissingItem[];
  checkedAt: string;
}

export interface InspectionMissingItem {
  kind: string;
  label: string;
  state: 'missing' | 'defective' | 'unverifiable' | string;
  message: string;
  sourceOfTruth: string;
  /** 为什么这一项重要（页面给人话，不复制后端字段） */
  why: string;
  /** 下一步（后端给了 action 就用，否则按 kind 兜底） */
  next: string;
}

/** 缺件 kind → 人话解释「为什么重要」 */
export const INSPECTION_WHY: Record<string, string> = {
  script: '没有剧本正文，成片无从追溯，无法确认内容是否对应选题',
  shot_parse: '分镜没落库，成片与分镜表对不上，验收时无法逐镜核对',
  shot_image: '分镜图缺失，画面内容没有可复核的底稿',
  shot_video: '每镜视频不齐，成片可能是黑帧或占位画面',
  audio_track: '音轨缺失或损坏，成片会静音',
  subtitle: '字幕缺失或为空，成片无法交付给平台',
  final_video: '成片文件不存在或无法解码，下载出来也是坏文件',
  qa_report: '没有质检报告，无法确认画面质量，暂不放行',
  archive: '成片未归档，对象存储里没有可下载的副本',
};

/** 缺件 kind → 下一步（去哪补 / 找谁） */
export const INSPECTION_NEXT: Record<string, string> = {
  script: '回「剧本」阶段重新生成本集剧本',
  shot_parse: '回「分镜」阶段重新解析分镜（别重跑整集）',
  shot_image: '回「分镜」阶段补生成缺图的分镜',
  shot_video: '回「视频」阶段补跑缺视频的镜',
  audio_track: '回「配音」阶段重配缺音轨的镜',
  subtitle: '重新合成完整版以生成字幕',
  final_video: '重新合成完整版',
  qa_report: '重新合成可补跑质检；若仍不放行，请联系维护补跑质检',
  archive: '联系维护处理归档（对象存储写入失败）',
};

/** state → 中文（不把内部枚举甩给用户） */
export const INSPECTION_STATE_LABEL: Record<string, string> = {
  missing: '缺失',
  defective: '损坏/不合格',
  unverifiable: '无法确认',
  legacy: '历史未检',
  present: '齐全',
  not_applicable: '不适用',
};

/** 该项是否「要补」：required 且不是 present / not_applicable / legacy */
export function isBlockingItem(item: { required?: boolean; state?: string } | null | undefined): boolean {
  if (!item || item.required === false) return false;
  const st = String(item.state || '');
  return st === 'missing' || st === 'defective' || st === 'unverifiable';
}

export function inspectionMissingItems(items: unknown): InspectionMissingItem[] {
  const arr = Array.isArray(items) ? items : [];
  return arr
    .filter((x: any) => isBlockingItem(x))
    .map((x: any) => {
      const kind = String(x.kind || '');
      return {
        kind,
        label: String(x.label || kind || '未知必备件'),
        state: String(x.state || ''),
        message: String(x.message || ''),
        sourceOfTruth: String(x.source_of_truth || ''),
        why: INSPECTION_WHY[kind] || '该必备件不齐，成片无法确认可交付',
        next: String(x.action || INSPECTION_NEXT[kind] || '请联系维护处理'),
      };
    });
}

/**
 * 终检结果 → 页面视图。
 * - blocked / incomplete → 不放行；
 * - pass + legacy → **放行**，但主标签不说「通过」，改「通过（历史未检）」+ 灰蓝色；
 * - pass → 通过；
 * - 结果缺失（接口失败 / 未拿到）→ 按 incomplete 保守处理（不放行）。
 */
export function inspectionView(insp: {
  status?: string; legacy?: boolean; items?: unknown; checked_at?: string;
} | null | undefined): InspectionView {
  const status = String(insp?.status || '') as InspectionStatus;
  const known = status === 'blocked' || status === 'incomplete' || status === 'pass';
  const legacy = insp?.legacy === true;
  // ⚠ 两层分开存：blockers 只放「缺件/无法确认」，defects 只放「阻断」。
  // 混在一起会把 blocked 说成「成片缺件」——正是 78/84 那类被误标的毛病。
  const all = inspectionMissingItems(insp?.items);
  const defects = all.filter(b => b.state === 'defective');
  const blockers = all.filter(b => b.state !== 'defective');
  const checkedAt = String(insp?.checked_at || '');
  if (!known) {
    return {
      status: 'incomplete', legacy: false, qc: 'incomplete',
      label: '未齐件', tone: 'warn',
      hint: '没有拿到终检结果（接口失败或尚未核验），按「未齐件」处理，暂不放行',
      canDownload: false, blockers: [], defects: [], checkedAt,
    };
  }
  if (status === 'blocked') {
    return {
      status: 'blocked', legacy, qc: 'blocked',
      label: '有阻断', tone: 'bad',
      hint: '质检发现客观缺陷（画面损坏/不合格），修好之前不放行',
      canDownload: false, blockers, defects, checkedAt,
    };
  }
  if (status === 'incomplete') {
    return {
      status: 'incomplete', legacy, qc: 'incomplete',
      label: '未齐件', tone: 'warn',
      hint: '必备件不齐或无法确认，补齐之前不放行',
      canDownload: false, blockers, defects, checkedAt,
    };
  }
  // pass
  if (legacy) {
    return {
      status: 'pass', legacy: true, qc: 'pass',
      label: '通过（历史未检）', tone: 'neutral',
      hint: '旧片没有质检报告/清单，按历史口径放行；这不等于质检通过，画面质量未经核验',
      canDownload: true, blockers, defects, checkedAt,
    };
  }
  return {
    status: 'pass', legacy: false, qc: 'pass',
    label: '通过', tone: 'ok',
    hint: '必备件齐全、质检无阻断',
    canDownload: true, blockers, defects, checkedAt,
  };
}

/** 「重新核验」能不能真的解决问题：只有它不生成报告，得如实说明 */
export const REINSPECT_LABEL = '重新核验';
export const REINSPECT_HINT = '重新核验只重新检查现有产物，不会生成质检报告；缺件仍会缺件';
export const REINSPECT_DONE = '已重新核验，结果已刷新';
export const NO_REINSPECT_API_TEXT = '请联系维护补跑质检';

export function sourceLabelOf(source: string): { label: string; tone: Tone } {
  if (source === 'human') return { label: '人工', tone: 'cold' };
  if (source === 'rollback') return { label: '回滚', tone: 'warn' };
  return { label: 'AI', tone: 'muted' };
}
