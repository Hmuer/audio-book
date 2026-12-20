// 漫剧「起名」步骤（W399 后端契约；W405 前端）的纯展示/交互逻辑。
// 契约（verify/drama-names/report.md §4；真实代码 backend/app/api/drama_names_routes.py）：
//   GET  /api/drama/projects/{id}/names?candidates=3
//   GET  /api/drama/projects/{id}/names/candidates?slot=&batch=&count=
//   POST /api/drama/projects/{id}/names/{slot}/select   {name, locked?}
//   POST /api/drama/projects/{id}/names/{slot}/lock     {locked}
//   POST /api/drama/projects/{id}/names/skip            {skipped}
// 项目源字段里的 {{KINDn}} 模板由前端按 slots[].name / slots[].label 渲染，不把原始 {{...}} 显示给用户。
// 本文件不碰网络/DOM；tests/drama-names-w405.test.mjs 内联镜像。

import {
  KIND_LABELS, SLOT_NAME_RE, slotPendingLabel,
  type NameSlotSpec,
} from './placeholder';
import { namingCandidateTags, type NamingCandidate } from './naming';
import {
  buildResolveBody, parseInvalidation,
  type InvalidationDecision,
} from './drama';

export interface DramaNameSlot {
  slot: string;
  kind: string;
  kind_label?: string;
  role?: string | null;
  role_label?: string | null;
  label?: string;
  gender?: string | null;
  era?: string | null;
  tone?: unknown;
  count?: number;
  count_supported?: boolean;
  name?: string | null;
  current?: Record<string, any> | null;
  locked?: boolean;
  source?: string | null;
  missing?: boolean;
  candidates?: NamingCandidate[];
  next_batch?: number;
  warning?: string;
  candidate_error?: string;
}

export interface DramaNamesResp {
  drama_id: string;
  naming_enabled: boolean;
  has_slots: boolean;
  skipped: boolean;
  names_skipped: boolean;
  names_version: number;
  naming_version?: string | null;
  slots: DramaNameSlot[];
  entries: Record<string, any>[];
  unresolved_slots: string[];
  unsupported_slots: string[];
  available_names: Record<string, any>[];
  project_placeholders: { field?: string; token?: string }[];
}

export interface DramaNameCandidatesResp {
  slot?: string;
  batch?: number;
  next_batch?: number;
  candidates?: NamingCandidate[];
  current?: string | null;
  [k: string]: unknown;
}

/** 规范化 GET names：缺字段全部安全兜底（旧后端/坏响应不崩） */
export function normalizeDramaNamesResp(raw: unknown): DramaNamesResp {
  const r = (raw && typeof raw === 'object' ? raw : {}) as Record<string, any>;
  const slots: DramaNameSlot[] = [];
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
  const names = slots.map(s => s.slot);
  const unresolved = Array.isArray(r.unresolved_slots)
    ? r.unresolved_slots.map(String)
    : slots.filter(s => !String(s.name ?? '').trim()).map(s => s.slot);
  const unsupported = Array.isArray(r.unsupported_slots)
    ? r.unsupported_slots.map(String)
    : slots.filter(s => s.count_supported === false).map(s => s.slot);
  return {
    drama_id: String(r.drama_id ?? ''),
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
    project_placeholders: Array.isArray(r.project_placeholders) ? r.project_placeholders : [],
  };
}

export function dramaSlotMap(resp: DramaNamesResp | null | undefined): Map<string, DramaNameSlot> {
  const map = new Map<string, DramaNameSlot>();
  for (const s of resp?.slots || []) map.set(s.slot, s);
  return map;
}

export interface NameLookupLike {
  slots?: Array<{ slot?: string; label?: string; name?: string | null }>;
  available_names?: Array<Record<string, any>>;
  skipped?: boolean;
  names_skipped?: boolean;
}

/** 槽位 → 实名（slots[].name 优先；兼容 available_names 列表） */
export function dramaAvailableNameMap(resp: NameLookupLike | null | undefined): Record<string, string> {
  const out: Record<string, string> = {};
  for (const item of resp?.available_names || []) {
    if (!item || typeof item !== 'object') continue;
    const slot = String((item as any).slot ?? '').trim();
    const name = String((item as any).name ?? '').trim();
    if (slot && name) out[slot] = name;
  }
  for (const s of resp?.slots || []) {
    const slot = String(s?.slot ?? '').trim();
    const name = String(s?.name ?? '').trim();
    if (slot && name) out[slot] = name;
  }
  return out;
}

export function dramaUnresolvedSlots(resp: DramaNamesResp | null | undefined): string[] {
  if (!resp) return [];
  const fromField = (resp.unresolved_slots || []).filter(Boolean);
  if (fromField.length) return fromField;
  return (resp.slots || []).filter(s => !String(s.name ?? '').trim()).map(s => s.slot);
}

export function dramaSlotDisplayName(slot: DramaNameSlot | null | undefined): string {
  const name = String(slot?.name ?? '').trim();
  return name || '待命名';
}

/** 未选名时锁定不可用（后端 lock 无台账记录会 400） */
export function dramaSlotLockDisabled(slot: DramaNameSlot | null | undefined): boolean {
  if (!slot) return true;
  if (slot.count_supported === false) return true;
  return !String(slot.name ?? '').trim();
}

/** 候选生成/选名开关：起名关闭、已跳过、count>1、已锁定都禁用 */
export function dramaSlotGenerateDisabled(resp: DramaNamesResp | null | undefined, slot: DramaNameSlot | null | undefined): boolean {
  if (!resp || !slot) return true;
  if (!resp.has_slots) return true;
  if (!resp.naming_enabled) return true;
  if (resp.skipped) return true;
  if (slot.count_supported === false) return true;
  if (slot.locked) return true;
  return false;
}

/** 仅当前名存在且未锁定时可解锁/锁定；锁定本身不要求起名开启 */
export function dramaSlotLockActionDisabled(resp: DramaNamesResp | null | undefined, slot: DramaNameSlot | null | undefined): boolean {
  if (!resp || !slot) return true;
  if (slot.count_supported === false) return true;
  return !String(slot.name ?? '').trim();
}

/** 选中候选/手填：锁定槽位与服务关闭时禁用 */
export function dramaSlotSelectDisabled(resp: DramaNamesResp | null | undefined, slot: DramaNameSlot | null | undefined): boolean {
  if (!resp || !slot) return true;
  if (!resp.naming_enabled || resp.skipped) return true;
  if (slot.count_supported === false) return true;
  if (slot.locked) return true;
  return false;
}

/** 槽位可采用的推荐名（未选名 + 未锁 + 支持 + 起名开启 + 首个候选存在） */
export function dramaAdoptTargets(resp: DramaNamesResp | null | undefined): { slot: string; name: string; label: string }[] {
  if (!resp || !resp.has_slots || !resp.naming_enabled || resp.skipped) return [];
  const unresolved = new Set(dramaUnresolvedSlots(resp));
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

export function dramaCandidateTags(c: NamingCandidate | null | undefined): string[] {
  return namingCandidateTags(c);
}

/** API 错误可读文案（后端 detail 是中文；空则按 code 给中文兜底） */
export function dramaNameErrorText(e: unknown): string {
  const err = e as any;
  const raw = String(err?.message || e || '').replace(/^HTTP \d+:\s*/, '').trim();
  if (raw && raw !== '[object Object]' && !/^HTTP \d+$/.test(raw)) return raw;
  const code = dramaNameErrorCode(e);
  return DRAMA_NAME_ERROR_HINT[code] || '操作失败，请稍后重试';
}

export function dramaNameErrorCode(e: unknown): string {
  const err = e as any;
  return String(err?.body?.detail?.code || err?.body?.code || err?.code || '');
}

export const DRAMA_NAME_ERROR_HINT: Record<string, string> = {
  slot_locked: '槽位已锁定，请先解锁再改名',
  name_conflict: '本项目另一个槽位已使用同名，请换一个名字',
  NAME_ASSET_CONFLICT: '资产中存在同名项，请先处理同名资产再改名',
  insufficient_candidates: '候选不足，请手填或稍后重试',
  UNSUPPORTED_SLOT_COUNT: '该槽位 count>1，暂不支持多名字',
  NO_NAME_SLOTS: '该项目没有起名槽位（旧项目走旧行为）',
  NAME_SLOT_NOT_FOUND: '项目没有该槽位',
  invalid_name: '名字不合法（不能包含 {{ }} 或控制字符）',
  naming_banks_unavailable: '起名词库暂不可用，请稍后重试',
};

/** 候选接口换批：优先用响应 next_batch，缺失时在当前基础上 +1 */
export function dramaNextBatch(current: number, resp: unknown): number {
  const raw = Number((resp as any)?.next_batch);
  if (Number.isFinite(raw) && raw >= 0) return raw;
  const batch = Number((resp as any)?.batch);
  if (Number.isFinite(batch) && batch >= 0) return batch + 1;
  return Math.max(0, Number(current) || 0) + 1;
}

/* ------------------------- 项目源字段里的占位符渲染 ------------------------- */

export type DramaNameTextSegment =
  | { type: 'text'; text: string }
  | { type: 'slot'; raw: string; slot: string; kind: string; valid: boolean };

/** 有 `{{` 就需要走渲染（包含非法/残留的花括号，绝不把原始模板直接给用户看） */
export function dramaTextHasToken(text: unknown): boolean {
  return /\{\{/.test(String(text ?? ''));
}

/** 切分项目文本：合法 {{KINDn}} → slot；其它 {{...}} → 无效占位符（仍渲染为占位 chip） */
export function splitDramaNameText(text: unknown): DramaNameTextSegment[] {
  const raw = String(text ?? '');
  if (!raw) return [];
  const out: DramaNameTextSegment[] = [];
  const re = /\{\{([^{}]{1,120})\}\}/g;
  let last = 0;
  let m: RegExpExecArray | null;
  const pushText = (t: string) => {
    // 残留的孤立花括号不展示
    const cleaned = t.replace(/\{\{|\}\}/g, '');
    if (cleaned) out.push({ type: 'text', text: cleaned });
  };
  while ((m = re.exec(raw)) !== null) {
    if (m.index > last) pushText(raw.slice(last, m.index));
    const inner = m[1].trim();
    const match = SLOT_NAME_RE.exec(inner);
    if (match) {
      out.push({ type: 'slot', raw: m[0], slot: inner, kind: match[1], valid: true });
    } else {
      out.push({ type: 'slot', raw: m[0], slot: '', kind: '', valid: false });
    }
    last = m.index + m[0].length;
  }
  if (last < raw.length) pushText(raw.slice(last));
  return out;
}

export function dramaFallbackSlotLabel(
  slot: string,
  kind: string,
  fallbackSlots?: NameSlotSpec[] | null,
): string {
  const k = String(kind || '').trim().toUpperCase();
  const spec = (fallbackSlots || []).find(s => String(s?.slot || '').trim() === String(slot || '').trim());
  if (spec) return slotPendingLabel(spec);
  if (k && KIND_LABELS[k]) return `待命名·${KIND_LABELS[k]}`;
  return '待命名';
}

export interface DramaNameChunk {
  type: 'text' | 'chip';
  text?: string;
  slot?: string;
  kind?: string;
  name?: string;
  label?: string;
  resolved?: boolean;
  invalid?: boolean;
  tooltip?: string;
}

export interface DramaNameChunkOptions {
  /**
   * 显式开关：是否允许使用台账实名渲染。
   * - false（如 names_skipped=true）：一律渲染为占位 label，不显示台账名；
   * - 缺省：按 names.skipped / names.names_skipped 自动判断。
   */
  useLedgerNames?: boolean;
}

/**
 * 项目文本 → 可渲染片段：
 * - 已解析：实名 chip（slots[].name / available_names）；
 * - 未解析：后端 label（待命名·主角（女·古风））；names 未加载/失败时回退 slotPendingLabel/类型标签；
 * - 非法/残留：待命名 chip（绝不显示原始 {{...}}）。
 */
export function dramaNameChunks(
  text: unknown,
  names?: NameLookupLike | null,
  fallbackSlots?: NameSlotSpec[] | null,
  opts: DramaNameChunkOptions = {},
): DramaNameChunk[] {
  const slotMap = new Map<string, { label?: string; name?: string | null }>();
  for (const s of names?.slots || []) {
    const slot = String(s?.slot ?? '').trim();
    if (slot) slotMap.set(slot, s);
  }
  const useLedgerNames = opts.useLedgerNames ?? !(names?.skipped || names?.names_skipped);
  const nameMap = useLedgerNames && names ? dramaAvailableNameMap(names) : {};
  return splitDramaNameText(text).map(seg => {
    if (seg.type === 'text') return { type: 'text' as const, text: seg.text };
    if (!seg.valid) {
      return {
        type: 'chip' as const, slot: '', kind: '', resolved: false, invalid: true,
        label: '待命名', tooltip: '无法识别的占位符',
      };
    }
    const s = slotMap.get(seg.slot);
    const name = useLedgerNames ? String(s?.name || nameMap[seg.slot] || '').trim() : '';
    if (name) {
      return {
        type: 'chip' as const, slot: seg.slot, kind: seg.kind, name, resolved: true,
        label: name, tooltip: `槽位 ${seg.slot} · 已选：${name}`,
      };
    }
    const label = String(s?.label || '').trim() || dramaFallbackSlotLabel(seg.slot, seg.kind, fallbackSlots);
    return {
      type: 'chip' as const, slot: seg.slot, kind: seg.kind, name: '', resolved: false,
      label, tooltip: `槽位 ${seg.slot} · ${label} · 尚未命名`,
    };
  });
}

/* ------------------------------ 改名确认 ------------------------------ */

export interface DramaRenameConfirmView {
  slot: string;
  oldName: string;
  newName: string;
  title: string;
  message: string;
  episodeIds: string[];
  shotCount: number;
  invalidationIds: number[];
  requiresConfirm: boolean;
}

export function dramaSelectRequiresConfirm(resp: unknown): boolean {
  const r = (resp && typeof resp === 'object' ? resp : {}) as Record<string, any>;
  if (r.requires_confirm === true) return true;
  if (Array.isArray(r.affected_episode_ids) && r.affected_episode_ids.length > 0) return true;
  if (Array.isArray(r.invalidations) && r.invalidations.some((x: any) => x && (x.status || 'pending') === 'pending')) return true;
  return false;
}

/** POST select 响应 → 改名确认框展示数据（受影响集/镜头、待处理失效 id） */
export function renameConfirmView(resp: unknown, slotLabel?: string): DramaRenameConfirmView {
  const r = (resp && typeof resp === 'object' ? resp : {}) as Record<string, any>;
  const eps: string[] = [];
  const shots: string[] = [];
  const pushUniq = (arr: string[], v: unknown) => {
    const s = String(v ?? '').trim();
    if (s && !arr.includes(s)) arr.push(s);
  };
  for (const x of Array.isArray(r.affected_episode_ids) ? r.affected_episode_ids : []) pushUniq(eps, x);
  for (const x of Array.isArray(r.affected_shot_ids) ? r.affected_shot_ids : []) pushUniq(shots, x);
  const invIds: number[] = [];
  for (const raw of Array.isArray(r.invalidations) ? r.invalidations : []) {
    const inv = parseInvalidation(raw);
    if (!inv) continue;
    if (inv.pending && !invIds.includes(inv.id)) invIds.push(inv.id);
    for (const e of inv.episodeIds) pushUniq(eps, e);
    for (const s of inv.shotIds) pushUniq(shots, s);
  }
  const slot = String(r.slot ?? '').trim();
  const oldName = String(r.old_name ?? '').trim();
  const newName = String(r.name ?? '').trim();
  const label = String(slotLabel || '').trim() || slot || '槽位';
  const title = `${label}：${oldName || '待命名'} → ${newName || '待命名'}`;
  const message = `改名会让本项目 ${eps.length} 集 / ${shots.length} 个镜头待处理，不会自动替换已生成文本。`;
  return {
    slot, oldName, newName, title, message,
    episodeIds: eps, shotCount: shots.length, invalidationIds: invIds,
    requiresConfirm: dramaSelectRequiresConfirm(r),
  };
}

/**
 * 改名确认后的 resolve 请求列表：每个 pending 失效调用一次
 * POST /api/drama/content-invalidations/{id}/resolve，三选一 keep_all/discard_all/discard_selected。
 */
export function buildRenameResolveRequests(
  resp: unknown,
  decision: InvalidationDecision,
  selectedEpisodeIds: string[],
  note?: string,
): { ok: boolean; error: string; requests: { id: number; body: Record<string, unknown> }[] } {
  const r = (resp && typeof resp === 'object' ? resp : {}) as Record<string, any>;
  const selected = new Set((selectedEpisodeIds || []).map(String));
  const requests: { id: number; body: Record<string, unknown> }[] = [];
  for (const raw of Array.isArray(r.invalidations) ? r.invalidations : []) {
    const inv = parseInvalidation(raw);
    if (!inv || !inv.pending) continue;
    const eps = decision === 'discard_selected' && inv.episodeIds.length
      ? inv.episodeIds.filter(id => selected.has(id))
      : selectedEpisodeIds;
    const built = buildResolveBody(decision, eps, note);
    if (!built.ok) return { ok: false, error: built.error, requests: [] };
    requests.push({ id: inv.id, body: built.body });
  }
  return { ok: true, error: '', requests };
}
