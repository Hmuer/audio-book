// 小说「起名」阶段（W405 后端契约 / W408 前端）的纯展示/交互逻辑。
// 契约（verify/novel-names/report.md §2.8；backend/app/api/novel_names_routes.py）：
//   GET  /api/novel/jobs/{job_id}/names?candidates=3
//   GET  /api/novel/jobs/{job_id}/names/candidates?slot=&batch=&count=
//   POST /api/novel/jobs/{job_id}/names/{slot}/select  {name}（两段确认时第二次带 confirm:true）
//   POST /api/novel/jobs/{job_id}/names/{slot}/lock    {locked}
//   POST /api/novel/jobs/{job_id}/names/skip           {skipped}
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

export function novelUnresolvedSlots(resp: NovelNamesResp | null | undefined): string[] {
  if (!resp) return [];
  const fromField = (resp.unresolved_slots || []).filter(Boolean);
  if (fromField.length) return fromField;
  return (resp.slots || []).filter(s => !String(s.name ?? '').trim()).map(s => s.slot);
}

export function novelNamedCount(resp: NovelNamesResp | null | undefined): number {
  return (resp?.slots || []).filter(s => String(s.name ?? '').trim()).length;
}

export function novelNamesDone(resp: NovelNamesResp | null | undefined): boolean {
  if (!resp) return false;
  if (!resp.has_slots) return true;
  if (resp.skipped || resp.names_skipped) return true;
  if (!resp.slots.length) return true;
  return novelUnresolvedSlots(resp).length === 0;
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

/** 起名阶段主按钮文案：无任何已定名 → 生成推荐名；已有定名 → 重新起名 */
export function novelStageButtonLabel(resp: NovelNamesResp | null | undefined): string {
  return novelNamedCount(resp) > 0 ? '重新起名' : '生成推荐名';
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
