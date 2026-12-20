// 小说「起名」阶段（W405 后端契约 / W408 前端）的纯展示/交互逻辑。
// 契约（verify/novel-names/report.md §2.8；backend/app/api/novel_names_routes.py）：
//   GET  /api/novel/jobs/{job_id}/names?candidates=3
//   GET  /api/novel/jobs/{job_id}/names/candidates?slot=&batch=&count=
//   POST /api/novel/jobs/{job_id}/names/{slot}/select  {name}（两段确认时第二次带 confirm:true）
//   POST /api/novel/jobs/{job_id}/names/{slot}/lock    {locked}
//   POST /api/novel/jobs/{job_id}/names/skip           {skipped}
//   POST /api/novel/jobs/{job_id}/names/reroll         {confirm:false}（W413 两段式重抽）
// 本文件不碰网络/DOM；tests/novel-names-w408.test.mjs 内联镜像。

import type { DramaNameSlot } from './dramaNames';
import { namingCandidateTags, type NamingCandidate } from './naming';

export type NovelNameSlot = DramaNameSlot;

export interface NovelNamesResp {
  novel_job_id: string;
  stage?: string | null;
  status?: string | null;
  naming_enabled: boolean;
  has_slots: boolean;
  skipped: boolean;
  names_skipped: boolean;
  names_version: number;
  naming_version?: string | null;
  slots: NovelNameSlot[];
  entries: Record<string, any>[];
  unresolved_slots: string[];
  unsupported_slots: string[];
  available_names: Record<string, any>[];
  job_placeholders: { field?: string; token?: string }[];
}

export interface NovelNameCandidatesResp {
  slot?: string;
  batch?: number;
  next_batch?: number;
  candidates?: NamingCandidate[];
  current?: string | null;
  [k: string]: unknown;
}

/** 规范化 GET novel names：缺字段安全兜底 */
export function normalizeNovelNamesResp(raw: unknown): NovelNamesResp {
  const r = (raw && typeof raw === 'object' ? raw : {}) as Record<string, any>;
  const slots: NovelNameSlot[] = [];
  for (const x of Array.isArray(r.slots) ? r.slots : []) {
    if (!x || typeof x !== 'object') continue;
    const slot = String(x.slot ?? '').trim();
    if (!slot) continue;
    slots.push({
      ...x,
      slot,
      kind: String(x.kind ?? slot.replace(/\d+$/, '') ?? '').toUpperCase(),
      name: x.name == null ? null : String(x.name),
      locked: !!x.locked,
      count: Number(x.count ?? 1) || 1,
      count_supported: x.count_supported !== false,
      candidates: Array.isArray(x.candidates) ? x.candidates : [],
      next_batch: Number.isFinite(Number(x.next_batch)) ? Number(x.next_batch) : 1,
    });
  }
  const unresolved = Array.isArray(r.unresolved_slots)
    ? r.unresolved_slots.map(String)
    : slots.filter(s => !String(s.name ?? '').trim()).map(s => s.slot);
  const unsupported = Array.isArray(r.unsupported_slots)
    ? r.unsupported_slots.map(String)
    : slots.filter(s => s.count_supported === false).map(s => s.slot);
  return {
    novel_job_id: String(r.novel_job_id ?? r.job_id ?? ''),
    stage: r.stage == null ? null : String(r.stage),
    status: r.status == null ? null : String(r.status),
    naming_enabled: r.naming_enabled !== false,
    has_slots: r.has_slots === true || slots.length > 0,
    skipped: r.skipped === true || r.names_skipped === true,
    names_skipped: r.names_skipped === true || r.skipped === true,
    names_version: Number.isFinite(Number(r.names_version)) ? Number(r.names_version) : 0,
    naming_version: r.naming_version == null ? null : String(r.naming_version),
    slots,
    entries: Array.isArray(r.entries) ? r.entries : [],
    unresolved_slots: unresolved,
    unsupported_slots: unsupported,
    available_names: Array.isArray(r.available_names) ? r.available_names : [],
    job_placeholders: Array.isArray(r.job_placeholders) ? r.job_placeholders : [],
  };
}

export function novelSlotMap(resp: NovelNamesResp | null | undefined): Map<string, NovelNameSlot> {
  const map = new Map<string, NovelNameSlot>();
  for (const s of resp?.slots || []) map.set(s.slot, s);
  return map;
}

/**
 * W417：count>1（count_supported=false）的槽位不支持起名/多名字，不算「未命名」。
 * 以后端 unsupported_slots 为主；字段缺失/为空时回退到 slots 上 count_supported===false 的槽位。
 */
export function novelUnsupportedSlots(resp: NovelNamesResp | null | undefined): string[] {
  if (!resp) return [];
  const seen = new Set<string>();
  const out: string[] = [];
  const push = (v: unknown) => {
    const s = String(v ?? '').trim();
    if (s && !seen.has(s)) { seen.add(s); out.push(s); }
  };
  for (const s of resp.unsupported_slots || []) push(s);
  for (const s of resp.slots || []) if (s.count_supported === false) push(s.slot);
  return out;
}

/**
 * W417：未命名槽位 = 可命名（count_supported!==false）且还没有名字。
 * 以后端 unresolved_slots 为主，但过滤掉 count>1 槽位（防旧后端/兜底路径混入）；
 * 字段缺失或过滤后为空时从 slots 推断（同样排除 count>1）。
 */
export function novelUnresolvedSlots(resp: NovelNamesResp | null | undefined): string[] {
  if (!resp) return [];
  const unsupported = new Set(novelUnsupportedSlots(resp));
  const bySlot = novelSlotMap(resp);
  const fromField = (resp.unresolved_slots || [])
    .map(x => String(x ?? '').trim())
    .filter(s => s && !unsupported.has(s) && bySlot.get(s)?.count_supported !== false);
  if (fromField.length) return Array.from(new Set(fromField));
  return (resp.slots || [])
    .filter(s => s.count_supported !== false && !unsupported.has(s.slot) && !String(s.name ?? '').trim())
    .map(s => s.slot);
}

/** 已命名数量：只算可命名槽位（与 novelActionableUnresolved / 后端新口径一致） */
export function novelNamedCount(resp: NovelNamesResp | null | undefined): number {
  return novelNameableSlots(resp).filter(s => String(s.name ?? '').trim()).length;
}

export function novelNamesDone(resp: NovelNamesResp | null | undefined): boolean {
  if (!resp) return false;
  if (!resp.has_slots) return true;
  if (resp.skipped || resp.names_skipped) return true;
  // count>1 槽位不参与起名，不阻塞「起名」完成判定
  if (!novelNameableSlots(resp).length) return true;
  return novelActionableUnresolved(resp).length === 0;
}

/* ------------------------------ 顶部时间线「② 起名」节点（W420） ------------------------------ */

export type NovelNamesStepState = 'done' | 'active' | 'skipped' | 'pending';

export interface NovelNamesStepView {
  /** done=绿色对勾；active=进行中样式；skipped=旧任务无槽位，保持灰色；pending=状态未就绪 */
  state: NovelNamesStepState;
  /** 节点 hover 提示 */
  title: string;
  /** 旧任务（has_slots=false）：无起名槽位，不参与起名 */
  legacy: boolean;
}

/**
 * 起名节点状态，全部以 GET names（has_slots / names_skipped / slots）为准（W417 口径）：
 * - 旧任务 has_slots=false → skipped（灰色，不显示对勾），title「旧任务未带槽位，跳过起名」；
 * - 已跳过着名 或 可命名槽位全部已定名 → done（绿色对勾）；
 * - 仍有可命名槽位未命名 → active（进行中样式）；
 * - 数据尚未返回 → pending（中性，不闪错状态）。
 */
export function novelNamesStepView(
  resp: NovelNamesResp | null | undefined,
  opts: { hasSlots?: boolean | null; loading?: boolean; error?: boolean } = {},
): NovelNamesStepView {
  if (resp) {
    if (!resp.has_slots) return { state: 'skipped', title: '旧任务未带槽位，跳过起名', legacy: true };
    if (resp.skipped || resp.names_skipped) return { state: 'done', title: '已跳过着名', legacy: false };
    if (novelNamesDone(resp)) return { state: 'done', title: '起名已完成', legacy: false };
    const left = novelActionableUnresolved(resp).length;
    return { state: 'active', title: left > 0 ? `还有 ${left} 个槽位待命名` : '起名尚未完成', legacy: false };
  }
  if (opts.hasSlots === false) {
    return { state: 'skipped', title: '旧任务未带槽位，跳过起名', legacy: true };
  }
  return {
    state: 'pending',
    title: opts.error ? '起名状态暂不可用' : (opts.loading === false ? '起名状态待确认' : '起名状态读取中…'),
    legacy: false,
  };
}

export function novelSlotGenerateDisabled(resp: NovelNamesResp | null | undefined, slot: NovelNameSlot | null | undefined): boolean {
  if (!resp || !slot) return true;
  if (!resp.has_slots) return true;
  if (!resp.naming_enabled) return true;
  if (resp.skipped) return true;
  if (slot.count_supported === false) return true;
  if (slot.locked) return true;
  return false;
}

export function novelSlotSelectDisabled(resp: NovelNamesResp | null | undefined, slot: NovelNameSlot | null | undefined): boolean {
  if (!resp || !slot) return true;
  if (!resp.naming_enabled || resp.skipped) return true;
  if (slot.count_supported === false) return true;
  if (slot.locked) return true;
  return false;
}

export function novelSlotLockActionDisabled(resp: NovelNamesResp | null | undefined, slot: NovelNameSlot | null | undefined): boolean {
  if (!resp || !slot) return true;
  if (slot.count_supported === false) return true;
  return !String(slot.name ?? '').trim();
}

/** 未选名时锁定不可用（提示先选定名字） */
export function novelSlotLockDisabled(slot: NovelNameSlot | null | undefined): boolean {
  if (!slot) return true;
  if (slot.count_supported === false) return true;
  return !String(slot.name ?? '').trim();
}

/** 可显式采用的推荐名：未选名 + 未锁 + 支持 + 起名开启 + 未跳过 + 首个候选存在 */
export function novelAdoptTargets(resp: NovelNamesResp | null | undefined): { slot: string; name: string; label: string }[] {
  if (!resp || !resp.has_slots || !resp.naming_enabled || resp.skipped) return [];
  const unresolved = new Set(novelUnresolvedSlots(resp));
  const out: { slot: string; name: string; label: string }[] = [];
  for (const s of resp.slots || []) {
    if (!unresolved.has(s.slot)) continue;
    if (String(s.name ?? '').trim()) continue;
    if (s.count_supported === false || s.locked) continue;
    const first = String(s.candidates?.[0]?.name ?? '').trim();
    if (!first) continue;
    out.push({ slot: s.slot, name: first, label: String(s.label || s.slot) });
  }
  return out;
}

/**
 * 起名阶段主按钮要做的事（W414，按后端真实状态，不靠本地猜）：
 * - 没有槽位 / 起名生成关闭 / 槽位为空 → none；
 * - 已跳过（names_skipped）→ reroll（后端确认后清 skipped、恢复使用新名字）；
 * - 还没有任何定名，或仍有未命名槽位 → fill（走现有 POST /stage/names 补齐缺失槽位）；
 * - 全部槽位已定名 → reroll（POST /names/reroll 两段式，真正重抽未锁定槽位）。
 */
export type NovelNamesAction = 'none' | 'fill' | 'reroll';

/** 可命名的槽位：count_supported=false（count>1）的槽位不参与补齐/重抽/选名 */
export function novelNameableSlots(resp: NovelNamesResp | null | undefined): NovelNameSlot[] {
  return (resp?.slots || []).filter(s => s.count_supported !== false);
}

/** 可命名槽位里仍未命名的（count>1 槽位不算未命名，否则永远无法走到「重新起名」） */
export function novelActionableUnresolved(resp: NovelNamesResp | null | undefined): NovelNameSlot[] {
  return novelNameableSlots(resp).filter(s => !String(s.name ?? '').trim());
}

export function novelNamesAction(resp: NovelNamesResp | null | undefined): NovelNamesAction {
  if (!resp || !resp.has_slots || !resp.naming_enabled) return 'none';
  const nameable = novelNameableSlots(resp);
  if (!nameable.length) return 'none';
  if (resp.skipped || resp.names_skipped) return 'reroll';
  const named = nameable.filter(s => String(s.name ?? '').trim()).length;
  if (named === 0) return 'fill';
  if (novelActionableUnresolved(resp).length > 0) return 'fill';
  return 'reroll';
}

/**
 * 起名阶段主按钮文案：没生成过 → 生成推荐名；部分已定名仍有未命名 → 补齐推荐名；
 * 全部已定名（或已跳过着名）→ 重新起名。不写「重新生成」。
 */
export function novelStageButtonLabel(resp: NovelNamesResp | null | undefined): string {
  const nameable = novelNameableSlots(resp);
  const named = nameable.filter(s => String(s.name ?? '').trim()).length;
  const unresolved = novelActionableUnresolved(resp).length;
  if (named === 0) return '生成推荐名';
  if (resp?.skipped || resp?.names_skipped) return '重新起名';
  if (unresolved > 0) return '补齐推荐名';
  return '重新起名';
}

export function novelCandidateTags(c: NamingCandidate | null | undefined): string[] {
  return namingCandidateTags(c);
}

export const NOVEL_NAME_ERROR_HINT: Record<string, string> = {
  NAME_CONFLICT: '本书已有同名角色或同名槽位，请换一个名字',
  name_conflict: '本书已有同名角色或同名槽位，请换一个名字',
  NAME_ASSET_CONFLICT: '本书已有同名角色，请先处理同名角色再改名',
  SLOT_LOCKED: '槽位已锁定，请先解锁再改名',
  slot_locked: '槽位已锁定，请先解锁再改名',
  NO_NAME_SLOTS: '该任务没有起名槽位（旧任务走旧行为）',
  UNSUPPORTED_SLOT_COUNT: '该槽位 count>1，暂不支持多名字',
  NAME_SLOT_NOT_FOUND: '任务没有该槽位',
  INSUFFICIENT: '候选不足，请手填或稍后重试',
  insufficient_candidates: '候选不足，请手填或稍后重试',
  BANKS: '起名词库暂不可用，请稍后重试',
  naming_banks_unavailable: '起名词库暂不可用，请稍后重试',
  INVALID_NAME: '名字不合法（不能包含 {{ }} 或控制字符）',
  invalid_name: '名字不合法（不能包含 {{ }} 或控制字符）',
};

export function novelNameErrorCode(e: unknown): string {
  const err = e as any;
  return String(err?.body?.detail?.code || err?.body?.code || err?.code || '');
}

/** 小说起名错误可读中文：优先后端 detail 文案，空则按 code 给中文兜底 */
export function novelNameErrorText(e: unknown): string {
  const err = e as any;
  const raw = String(err?.message || e || '').replace(/^HTTP \d+:\s*/, '').trim();
  if (raw && raw !== '[object Object]' && !/^HTTP \d+$/.test(raw)) return raw;
  const code = novelNameErrorCode(e);
  return NOVEL_NAME_ERROR_HINT[code] || NOVEL_NAME_ERROR_HINT[code.toUpperCase()] || '操作失败，请稍后重试';
}

export function novelNextBatch(current: number, resp: unknown): number {
  const raw = Number((resp as any)?.next_batch);
  if (Number.isFinite(raw) && raw >= 0) return raw;
  const batch = Number((resp as any)?.batch);
  if (Number.isFinite(batch) && batch >= 0) return batch + 1;
  return Math.max(0, Number(current) || 0) + 1;
}

/* ------------------------------ 改名两段确认 ------------------------------ */

/**
 * 是否需要弹两段确认：
 * - 新后端：`applied === false && requires_confirm === true`；
 * - 兼容旧版：`requires_confirm === true` 且响应里没有 `renamed`/`applied`；
 * - 首次起名（hadName=false）永不确认；旧版直接生效（renamed 存在）也不确认。
 */
export function novelSelectNeedsConfirm(resp: unknown, hadName: boolean): boolean {
  if (!hadName) return false;
  if (!resp || typeof resp !== 'object') return false;
  const r = resp as Record<string, any>;
  if (r.applied === false && r.requires_confirm === true) return true;
  if (r.requires_confirm === true && r.applied === undefined && r.renamed === undefined) return true;
  return false;
}

/** 确认后的响应是否真正生效（新后端 applied=false 表示仍未生效） */
export function novelSelectConfirmedOk(resp: unknown): boolean {
  if (!resp || typeof resp !== 'object') return false;
  return (resp as Record<string, any>).applied !== false;
}

export interface NovelRenameConfirmView {
  slot: string;
  oldName: string;
  newName: string;
  title: string;
  message: string;
  chapterIdxs: number[];
  outlinePaths: string[];
  updatedCharacters: { id?: number; name?: string }[];
  requiresConfirm: boolean;
}

export function novelRenameConfirmView(resp: unknown, slotLabel?: string): NovelRenameConfirmView {
  const r = (resp && typeof resp === 'object' ? resp : {}) as Record<string, any>;
  const chapters: number[] = [];
  const outlines: string[] = [];
  const pushChapter = (v: unknown) => {
    const n = Number(v);
    if (Number.isFinite(n) && !chapters.includes(n)) chapters.push(n);
  };
  const pushOutline = (v: unknown) => {
    const s = String(v ?? '').trim();
    if (s && !outlines.includes(s)) outlines.push(s);
  };
  for (const x of Array.isArray(r.affected_chapter_idxs) ? r.affected_chapter_idxs : []) pushChapter(x);
  for (const x of Array.isArray(r.affected_outline_paths) ? r.affected_outline_paths : []) pushOutline(x);
  // 兼容响应只在 invalidations 里带受影响信息的情况
  const invs = Array.isArray(r.invalidations) ? r.invalidations : [];
  const lastInv = invs.length ? invs[invs.length - 1] : null;
  if (lastInv && typeof lastInv === 'object') {
    if (!chapters.length) for (const x of Array.isArray(lastInv.affected_chapter_idxs) ? lastInv.affected_chapter_idxs : []) pushChapter(x);
    if (!outlines.length) for (const x of Array.isArray(lastInv.affected_outline_paths) ? lastInv.affected_outline_paths : []) pushOutline(x);
  }
  const slot = String(r.slot ?? '').trim();
  const oldName = String(r.old_name ?? '').trim();
  const newName = String(r.name ?? '').trim();
  const label = String(slotLabel || '').trim() || slot || '槽位';
  const updatedCharacters = Array.isArray(r.updated_characters)
    ? r.updated_characters.filter((x: any) => x && typeof x === 'object').map((x: any) => ({ id: x.id, name: x.name }))
    : [];
  const title = `${label}：${oldName || '待命名'} → ${newName || '待命名'}`;
  const message = `影响 ${chapters.length} 章、${outlines.length} 条大纲；不会自动替换已写正文`;
  return {
    slot, oldName, newName, title, message,
    chapterIdxs: chapters, outlinePaths: outlines, updatedCharacters,
    requiresConfirm: r.requires_confirm === true || chapters.length > 0 || outlines.length > 0,
  };
}

/** 旧版直接生效/已确认生效时的提示文案（无受影响项时给普通选名提示） */
export function novelRenameNotice(resp: unknown, slotLabel?: string): string {
  const v = novelRenameConfirmView(resp, slotLabel);
  if (v.chapterIdxs.length || v.outlinePaths.length) return `改名已生效：${v.message}`;
  if (v.updatedCharacters.length) return `改名已生效：已同步 ${v.updatedCharacters.length} 个角色名；不会自动替换已写正文`;
  return '';
}

/* ------------------------------ 一键重抽（W413 后端 / W414 前端） ------------------------------ */

export interface NovelRerollChange {
  slot: string;
  kind: string;
  kind_label: string;
  label: string;
  role: string;
  role_label: string;
  old_name: string;
  new_name: string;
  tier: string;
  degraded: boolean;
  dropped_filters: string[];
  affected_chapter_idxs: number[];
  affected_outline_paths: string[];
}

export interface NovelRerollFailed {
  slot: string;
  code: string;
  error: string;
}

export interface NovelRerollView {
  applied: boolean;
  requiresConfirm: boolean;
  noChange: boolean;
  namingEnabled: boolean;
  changes: NovelRerollChange[];
  lockedSkipped: string[];
  unsupportedSlots: string[];
  failedSlots: NovelRerollFailed[];
  chapterIdxs: number[];
  outlinePaths: string[];
  updatedCharacters: { id?: number; name?: string }[];
  namesVersion: number | null;
  batch: number | null;
  staleAfterRename: boolean;
}

function rerollStrList(v: unknown): string[] {
  return Array.isArray(v) ? v.map(x => String(x ?? '').trim()).filter(Boolean) : [];
}
function rerollNumList(v: unknown): number[] {
  const out: number[] = [];
  for (const x of Array.isArray(v) ? v : []) {
    const n = Number(x);
    if (Number.isFinite(n) && !out.includes(n)) out.push(n);
  }
  return out;
}

/** 规范化 POST .../names/reroll 的响应（预览或确认同一形状） */
export function normalizeNovelReroll(raw: unknown): NovelRerollView {
  const r = (raw && typeof raw === 'object' ? raw : {}) as Record<string, any>;
  const changes: NovelRerollChange[] = [];
  for (const x of Array.isArray(r.changes) ? r.changes : []) {
    if (!x || typeof x !== 'object') continue;
    const slot = String(x.slot ?? '').trim();
    if (!slot) continue;
    changes.push({
      slot,
      kind: String(x.kind ?? ''),
      kind_label: String(x.kind_label ?? ''),
      label: String(x.label ?? slot),
      role: String(x.role ?? ''),
      role_label: String(x.role_label ?? ''),
      old_name: String(x.old_name ?? '').trim(),
      new_name: String(x.new_name ?? x.name ?? '').trim(),
      tier: String(x.tier ?? 'full'),
      degraded: x.degraded === true || (x.tier != null && String(x.tier) !== 'full'),
      dropped_filters: rerollStrList(x.dropped_filters),
      affected_chapter_idxs: rerollNumList(x.affected_chapter_idxs),
      affected_outline_paths: rerollStrList(x.affected_outline_paths),
    });
  }
  const failedSlots: NovelRerollFailed[] = [];
  for (const x of Array.isArray(r.failed_slots) ? r.failed_slots : []) {
    if (typeof x === 'string') { if (x.trim()) failedSlots.push({ slot: x.trim(), code: '', error: '' }); continue; }
    if (!x || typeof x !== 'object') continue;
    const slot = String(x.slot ?? '').trim();
    if (!slot) continue;
    failedSlots.push({
      slot,
      code: String(x.code ?? '').trim(),
      error: String(x.error ?? '').trim(),
    });
  }
  const chapters = rerollNumList(r.affected_chapter_idxs);
  const outlines = rerollStrList(r.affected_outline_paths);
  const noChange = r.no_change === true || changes.length === 0;
  return {
    applied: r.applied !== false,
    requiresConfirm: r.requires_confirm === true,
    noChange,
    namingEnabled: r.naming_enabled !== false,
    changes,
    lockedSkipped: rerollStrList(r.locked_skipped_slots),
    unsupportedSlots: rerollStrList(r.unsupported_slots),
    failedSlots,
    chapterIdxs: chapters,
    outlinePaths: outlines,
    updatedCharacters: Array.isArray(r.updated_characters)
      ? r.updated_characters.filter((x: any) => x && typeof x === 'object').map((x: any) => ({ id: x.id, name: x.name }))
      : [],
    namesVersion: r.names_version == null || !Number.isFinite(Number(r.names_version)) ? null : Number(r.names_version),
    batch: r.batch == null || !Number.isFinite(Number(r.batch)) ? null : Number(r.batch),
    staleAfterRename: r.stale_after_rename === true,
  };
}

/** 预览响应的两段确认判定：有 changes 且后端明确未生效/要求确认 */
export function novelRerollNeedsConfirm(resp: unknown): boolean {
  const v = normalizeNovelReroll(resp);
  if (!v.changes.length) return false;
  if (v.applied === false || v.requiresConfirm) return true;
  return false;
}

/** 确认响应是否真正生效（applied=false 表示仍未生效） */
export function novelRerollConfirmedOk(resp: unknown): boolean {
  if (!resp || typeof resp !== 'object') return false;
  return (resp as Record<string, any>).applied !== false;
}

export const NOVEL_REROLL_NO_CHANGE_TEXT = '没有可重抽的槽位（都已锁定或没有名字）';

/** 无变化 / 关闭时的可读提示；有变化返回空串 */
export function novelRerollNoChangeReason(view: NovelRerollView | null | undefined): string {
  if (!view) return NOVEL_REROLL_NO_CHANGE_TEXT;
  if (!view.namingEnabled) return '起名生成已关闭，无法重抽推荐名';
  if (view.noChange || view.changes.length === 0) return NOVEL_REROLL_NO_CHANGE_TEXT;
  return '';
}

/** 确认请求返回的名字是否与预览不一致（同版本严格一致；跨版本不保证） */
export function novelRerollChangesDiffer(
  a: NovelRerollChange[] | null | undefined,
  b: NovelRerollChange[] | null | undefined,
): boolean {
  const la = Array.isArray(a) ? a : [];
  const lb = Array.isArray(b) ? b : [];
  if (la.length !== lb.length) return true;
  const map = new Map(la.map(c => [c.slot, c]));
  for (const c of lb) {
    const p = map.get(c.slot);
    if (!p || p.old_name !== c.old_name || p.new_name !== c.new_name) return true;
  }
  return false;
}

export type SlotLabelLookup = (slot: string) => string;

function slotDisplay(slot: string, labelOf?: SlotLabelLookup): string {
  const label = String(labelOf ? labelOf(slot) || '' : '').trim();
  return label && label !== slot ? `${label}（${slot}）` : slot;
}

/** 锁定未动的槽位数量/列表 */
export function novelRerollLockedText(view: NovelRerollView, labelOf?: SlotLabelLookup): string {
  if (!view.lockedSkipped.length) return '';
  return `已锁定未重抽 ${view.lockedSkipped.length} 个：${view.lockedSkipped.map(s => slotDisplay(s, labelOf)).join('、')}`;
}

/** count>1 不参与重抽的槽位 */
export function novelRerollUnsupportedText(view: NovelRerollView, labelOf?: SlotLabelLookup): string {
  if (!view.unsupportedSlots.length) return '';
  return `count>1 不参与重抽 ${view.unsupportedSlots.length} 个：${view.unsupportedSlots.map(s => slotDisplay(s, labelOf)).join('、')}`;
}

/** 未能生成新名、保持原名的槽位（不阻塞其余槽位） */
export function novelRerollFailedText(view: NovelRerollView, labelOf?: SlotLabelLookup): string {
  if (!view.failedSlots.length) return '';
  const items = view.failedSlots.map(f => {
    const why = f.error || f.code || '候选不足';
    return `${slotDisplay(f.slot, labelOf)}：${why}`;
  });
  return `以下槽位未能生成新名、保持原名（不会让整次重抽失败）：${items.join('；')}`;
}

/** 确认框里的受影响说明 */
export function novelRerollImpactMessage(view: NovelRerollView): string {
  return `影响 ${view.chapterIdxs.length} 章、${view.outlinePaths.length} 条大纲；不会自动替换已写正文`;
}

/** 确认生效后的提示（附预览不一致/失败/角色同步信息） */
export function novelRerollNotice(view: NovelRerollView, previewDiffered = false): string {
  if (!view.changes.length) return NOVEL_REROLL_NO_CHANGE_TEXT;
  const parts: string[] = [
    `重抽已生效：${view.changes.length} 个槽位改名；${novelRerollImpactMessage(view)}`,
  ];
  if (view.updatedCharacters.length) parts.push(`已同步 ${view.updatedCharacters.length} 个角色名`);
  if (view.failedSlots.length) parts.push(`${view.failedSlots.length} 个槽位未生成新名、保持原名`);
  if (previewDiffered) parts.push('确认结果与预览不一致，已按本次结果刷新');
  return parts.join('；');
}
