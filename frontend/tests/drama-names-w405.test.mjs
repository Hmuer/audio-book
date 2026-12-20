/**
 * W405 漫剧「起名」步骤 UI（global names 标签）+ 项目页占位符展示渲染。
 * 纯 node：`node --test tests/drama-names-w405.test.mjs`
 *
 * 后端契约（W399 真实代码 backend/app/api/drama_names_routes.py / services/drama/names.py）：
 * - GET  /api/drama/projects/{id}/names?candidates=3
 * - GET  /api/drama/projects/{id}/names/candidates?slot=&batch=&count=
 * - POST /api/drama/projects/{id}/names/{slot}/select  {name, locked?}
 * - POST /api/drama/projects/{id}/names/{slot}/lock    {locked}
 * - POST /api/drama/projects/{id}/names/skip           {skipped}
 * 约定：路由 hash #/drama/:id/global/names；旧项目 has_slots=false 沿用旧流程；
 * 首次采用推荐名不在挂载时静默写；改名确认复用 content-invalidations resolve 三选一。
 */
import { deepStrictEqual, ok, strictEqual } from 'node:assert';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

const NAMES_LIB = new URL('../src/lib/dramaNames.ts', import.meta.url);
const NAMES_HOOK = new URL('../src/lib/useDramaNames.ts', import.meta.url);
const NAMES_TAB = new URL('../src/components/DramaNamesTab.tsx', import.meta.url);
const NAME_TEXT = new URL('../src/components/DramaNameText.tsx', import.meta.url);
const WORKBENCH = new URL('../src/components/DramaWorkbenchPage.tsx', import.meta.url);
const DRAMA_PAGE = new URL('../src/components/DramaPage.tsx', import.meta.url);
const OUTLINE = new URL('../src/components/DramaOutlineTab.tsx', import.meta.url);
const INLINE = new URL('../src/components/DramaInlineContent.tsx', import.meta.url);
const DRAMA_LIB = new URL('../src/lib/drama.ts', import.meta.url);
const API = new URL('../src/lib/api.ts', import.meta.url);
const read = u => readFileSync(u, 'utf8');

// ---------------- 镜像：lib/dramaNames.ts ----------------
const KIND_SOURCE = 'P|SECT|ORG|PET|BEAST|PLACE|SKILL|ITEM|TITLE|WORK';
const SLOT_NAME_RE = new RegExp(`^(${KIND_SOURCE})([1-9][0-9]?)$`);
const KIND_LABELS = {
  P: '人名', SECT: '宗门/门派', ORG: '组织/公司', PET: '宠物', BEAST: '妖兽/怪兽',
  PLACE: '地名', SKILL: '功法/技能', ITEM: '法宝/道具', TITLE: '称号', WORK: '书名/剧名',
};
const ROLE_LABELS = {
  protagonist: '主角', antagonist: '反派', supporting: '配角', functional: '功能角色',
  protagonist_faction: '主角阵营', core_scene: '核心场景', key_item: '关键道具',
};
function normalizeDramaNamesResp(raw) {
  const r = raw && typeof raw === 'object' ? raw : {};
  const slots = [];
  for (const x of Array.isArray(r.slots) ? r.slots : []) {
    if (!x || typeof x !== 'object') continue;
    const slot = String(x.slot ?? '').trim();
    if (!slot) continue;
    slots.push({
      ...x, slot,
      kind: String(x.kind ?? slot.replace(/\d+$/, '') ?? '').toUpperCase(),
      name: x.name == null ? null : String(x.name),
      locked: !!x.locked,
      count: Number(x.count ?? 1) || 1,
      count_supported: x.count_supported !== false,
      candidates: Array.isArray(x.candidates) ? x.candidates : [],
      next_batch: Number.isFinite(Number(x.next_batch)) ? Number(x.next_batch) : 1,
    });
  }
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
    unresolved_slots: Array.isArray(r.unresolved_slots)
      ? r.unresolved_slots.map(String)
      : slots.filter(s => !String(s.name ?? '').trim()).map(s => s.slot),
    unsupported_slots: Array.isArray(r.unsupported_slots)
      ? r.unsupported_slots.map(String)
      : slots.filter(s => s.count_supported === false).map(s => s.slot),
    available_names: Array.isArray(r.available_names) ? r.available_names : [],
    project_placeholders: Array.isArray(r.project_placeholders) ? r.project_placeholders : [],
  };
}
function dramaUnresolvedSlots(resp) {
  if (!resp) return [];
  const f = (resp.unresolved_slots || []).filter(Boolean);
  if (f.length) return f;
  return (resp.slots || []).filter(s => !String(s.name ?? '').trim()).map(s => s.slot);
}
function dramaAdoptTargets(resp) {
  if (!resp || !resp.has_slots || !resp.naming_enabled || resp.skipped) return [];
  const unresolved = new Set(dramaUnresolvedSlots(resp));
  const out = [];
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
function dramaSlotGenerateDisabled(resp, slot) {
  if (!resp || !slot) return true;
  if (!resp.has_slots) return true;
  if (!resp.naming_enabled) return true;
  if (resp.skipped) return true;
  if (slot.count_supported === false) return true;
  if (slot.locked) return true;
  return false;
}
function dramaSlotSelectDisabled(resp, slot) {
  if (!resp || !slot) return true;
  if (!resp.naming_enabled || resp.skipped) return true;
  if (slot.count_supported === false) return true;
  if (slot.locked) return true;
  return false;
}
function dramaSlotLockActionDisabled(resp, slot) {
  if (!resp || !slot) return true;
  if (slot.count_supported === false) return true;
  return !String(slot.name ?? '').trim();
}
function dramaSlotLockDisabled(slot) {
  if (!slot) return true;
  if (slot.count_supported === false) return true;
  return !String(slot.name ?? '').trim();
}
function dramaNextBatch(current, resp) {
  const raw = Number(resp?.next_batch);
  if (Number.isFinite(raw) && raw >= 0) return raw;
  const batch = Number(resp?.batch);
  if (Number.isFinite(batch) && batch >= 0) return batch + 1;
  return Math.max(0, Number(current) || 0) + 1;
}
const DRAMA_NAME_ERROR_HINT = {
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
function dramaNameErrorText(e) {
  const raw = String(e?.message || e || '').replace(/^HTTP \d+:\s*/, '').trim();
  if (raw && raw !== '[object Object]' && !/^HTTP \d+$/.test(raw)) return raw;
  const code = String(e?.body?.detail?.code || e?.body?.code || e?.code || '');
  return DRAMA_NAME_ERROR_HINT[code] || '操作失败，请稍后重试';
}
function dramaTextHasToken(text) {
  return /\{\{/.test(String(text ?? ''));
}
function splitDramaNameText(text) {
  const raw = String(text ?? '');
  if (!raw) return [];
  const out = [];
  const re = /\{\{([^{}]{1,120})\}\}/g;
  let last = 0;
  let m;
  const pushText = t => {
    const cleaned = t.replace(/\{\{|\}\}/g, '');
    if (cleaned) out.push({ type: 'text', text: cleaned });
  };
  while ((m = re.exec(raw)) !== null) {
    if (m.index > last) pushText(raw.slice(last, m.index));
    const inner = m[1].trim();
    const match = SLOT_NAME_RE.exec(inner);
    if (match) out.push({ type: 'slot', raw: m[0], slot: inner, kind: match[1], valid: true });
    else out.push({ type: 'slot', raw: m[0], slot: '', kind: '', valid: false });
    last = m.index + m[0].length;
  }
  if (last < raw.length) pushText(raw.slice(last));
  return out;
}
function slotPendingLabel(spec) {
  const role = ROLE_LABELS[spec.role] || KIND_LABELS[spec.kind] || spec.slot;
  const g = spec.gender === 'female' ? '女' : spec.gender === 'male' ? '男' : '';
  const e = spec.era === 'ancient' || spec.era === 'xianxia' ? '古风' : spec.era === 'modern' ? '现代' : '';
  const bits = [g, e].filter(Boolean);
  return `待命名·${role}${bits.length ? `（${bits.join('·')}）` : ''}`;
}
function dramaFallbackSlotLabel(slot, kind, fallbackSlots) {
  const k = String(kind || '').trim().toUpperCase();
  const spec = (fallbackSlots || []).find(s => String(s?.slot || '').trim() === String(slot || '').trim());
  if (spec) return slotPendingLabel(spec);
  if (k && KIND_LABELS[k]) return `待命名·${KIND_LABELS[k]}`;
  return '待命名';
}
function dramaNameChunks(text, names, fallbackSlots) {
  const slotMap = new Map((names?.slots || []).map(s => [s.slot, s]));
  const nameMap = {};
  for (const item of names?.available_names || []) {
    if (item?.slot && item?.name) nameMap[item.slot] = item.name;
  }
  for (const s of names?.slots || []) if (String(s.name ?? '').trim()) nameMap[s.slot] = String(s.name).trim();
  return splitDramaNameText(text).map(seg => {
    if (seg.type === 'text') return { type: 'text', text: seg.text };
    if (!seg.valid) return { type: 'chip', slot: '', kind: '', resolved: false, invalid: true, label: '待命名', tooltip: '无法识别的占位符' };
    const s = slotMap.get(seg.slot);
    const name = String(s?.name || nameMap[seg.slot] || '').trim();
    if (name) return { type: 'chip', slot: seg.slot, kind: seg.kind, name, resolved: true, label: name, tooltip: `槽位 ${seg.slot} · 已选：${name}` };
    const label = String(s?.label || '').trim() || dramaFallbackSlotLabel(seg.slot, seg.kind, fallbackSlots);
    return { type: 'chip', slot: seg.slot, kind: seg.kind, name: '', resolved: false, label, tooltip: `槽位 ${seg.slot} · ${label} · 尚未命名` };
  });
}
const INVALIDATION_DECISIONS = [
  { key: 'keep_all', label: '全部保留', desc: '保留现有下游产物，只清 stale 标记；不提交任何任务' },
  { key: 'discard_all', label: '全部作废', desc: '受影响集/镜全部标 stale，由你手动触发生成' },
  { key: 'discard_selected', label: '只作废所选集', desc: '仅所选集标 stale，其余按保留处理' },
];
function parseInvalidation(raw) {
  if (!raw || typeof raw !== 'object') return null;
  const id = Number(raw.id);
  if (!Number.isFinite(id)) return null;
  const eps = Array.isArray(raw.affected_episode_ids) ? raw.affected_episode_ids.map(String) : [];
  const shots = Array.isArray(raw.affected_shot_ids) ? raw.affected_shot_ids.map(String) : [];
  const status = String(raw.status || 'pending');
  return { id, status, episodeIds: eps, shotIds: shots, pending: status === 'pending' };
}
function buildResolveBody(decision, episodeIds, note) {
  const body = { decision };
  if (decision === 'discard_selected') {
    if (!episodeIds.length) return { ok: false, error: '请至少选择一集' };
    body.episode_ids = episodeIds;
  }
  if (note && note.trim()) body.note = note.trim().slice(0, 512);
  return { ok: true, body };
}
function dramaSelectRequiresConfirm(resp) {
  const r = resp && typeof resp === 'object' ? resp : {};
  if (r.requires_confirm === true) return true;
  if (Array.isArray(r.affected_episode_ids) && r.affected_episode_ids.length > 0) return true;
  if (Array.isArray(r.invalidations) && r.invalidations.some(x => x && (x.status || 'pending') === 'pending')) return true;
  return false;
}
function renameConfirmView(resp, slotLabel) {
  const r = resp && typeof resp === 'object' ? resp : {};
  const eps = [];
  const shots = [];
  const pushUniq = (arr, v) => {
    const s = String(v ?? '').trim();
    if (s && !arr.includes(s)) arr.push(s);
  };
  for (const x of Array.isArray(r.affected_episode_ids) ? r.affected_episode_ids : []) pushUniq(eps, x);
  for (const x of Array.isArray(r.affected_shot_ids) ? r.affected_shot_ids : []) pushUniq(shots, x);
  const invIds = [];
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
  return {
    slot, oldName, newName,
    title: `${label}：${oldName || '待命名'} → ${newName || '待命名'}`,
    message: `改名会让本项目 ${eps.length} 集 / ${shots.length} 个镜头待处理，不会自动替换已生成文本。`,
    episodeIds: eps, shotCount: shots.length, invalidationIds: invIds,
    requiresConfirm: dramaSelectRequiresConfirm(r),
  };
}
function buildRenameResolveRequests(resp, decision, selectedEpisodeIds, note) {
  const r = resp && typeof resp === 'object' ? resp : {};
  const selected = new Set((selectedEpisodeIds || []).map(String));
  const requests = [];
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
// 路由镜像
function parseDramaRoute(hash) {
  const h = hash.replace(/^#/, '').replace(/\/+$/, '');
  const mGlobal = h.match(/^\/drama\/([^/]+)\/global\/([^/]+)$/);
  if (mGlobal) return { name: 'drama-workbench', id: decodeURIComponent(mGlobal[1]), globalTab: decodeURIComponent(mGlobal[2]) };
  return null;
}
function buildWorkbenchHash(id, pos) {
  const base = `#/drama/${encodeURIComponent(id)}`;
  if (!pos) return base;
  if (pos.globalTab) return `${base}/global/${encodeURIComponent(pos.globalTab)}`;
  return base;
}

const SLOTS = [
  { slot: 'P1', kind: 'P', label: '待命名·主角（女·古风）', role: 'protagonist', gender: 'female', era: 'ancient', count: 1, count_supported: true, name: null, locked: false, next_batch: 1, candidates: [{ name: '林葭', pinyin: 'lin jia', tags: ['polyphone'] }, { name: '苏晚', pinyin: 'su wan' }] },
  { slot: 'SECT1', kind: 'SECT', label: '待命名·主角阵营（古风）', role: 'protagonist_faction', era: 'ancient', count: 1, count_supported: true, name: '玉京宗', locked: true, next_batch: 1, candidates: [] },
  { slot: 'ITEM1', kind: 'ITEM', label: '待命名·关键道具', role: 'key_item', count: 2, count_supported: false, name: null, locked: false, warning: 'count=2 暂不支持：一个槽位只维护 1 个名字；请拆成多个槽位或改为 count=1', next_batch: 1, candidates: [] },
];
const RES_EMPTY = normalizeDramaNamesResp({
  drama_id: 'd1', naming_enabled: true, has_slots: true, skipped: false,
  slots: SLOTS, unresolved_slots: ['P1', 'ITEM1'], unsupported_slots: ['ITEM1'],
  names_version: 0,
});

// ---------------- 路由 / 标签注册 ----------------
test('W405-1 路由 #/drama/:id/global/names 解析与回写', () => {
  const r = parseDramaRoute('#/drama/d1/global/names');
  deepStrictEqual(r, { name: 'drama-workbench', id: 'd1', globalTab: 'names' });
  strictEqual(buildWorkbenchHash('d1', { globalTab: 'names' }), '#/drama/d1/global/names');
  const lib = read(DRAMA_LIB);
  ok(lib.includes("{ key: 'names', label: '起名' }"));
  const wb = read(WORKBENCH);
  ok(wb.includes("gtab === 'names' ? <DramaNamesTab dramaId={id} push={push} />"));
  ok(wb.includes("(GLOBAL_TABS.find(t => t.key === globalTab)?.key as GlobalTabKey) || 'outline'"));
});

test('W405-2 起名标签走真实接口路径（names/candidates/select/lock/skip）', () => {
  const api = read(API);
  ok(api.includes('dramaNames: (dramaId: string, candidates = 3)'));
  ok(api.includes('/names?candidates=${encodeURIComponent(String(candidates))}'));
  ok(api.includes('dramaNameCandidates: (dramaId: string, slot: string, batch = 0, count = 5)'));
  ok(api.includes('/names/candidates?slot=${encodeURIComponent(slot)}&batch=${encodeURIComponent(String(batch))}&count=${encodeURIComponent(String(count))}'));
  ok(api.includes('dramaNameSelect: (dramaId: string, slot: string, name: string, locked?: boolean)'));
  ok(api.includes('/names/${encodeURIComponent(slot)}/select'));
  ok(api.includes('dramaNameLock: (dramaId: string, slot: string, locked: boolean)'));
  ok(api.includes('/names/${encodeURIComponent(slot)}/lock'));
  ok(api.includes('dramaNameSkip: (dramaId: string, skipped: boolean)'));
  ok(api.includes('/names/skip'));
});

// ---------------- has_slots=false / 跳过 / 关闭 ----------------
test('W405-3 旧项目 has_slots=false 只显示说明，不显示候选/按钮', () => {
  const resp = normalizeDramaNamesResp({ drama_id: 'old', has_slots: false, slots: [], naming_enabled: true });
  strictEqual(resp.has_slots, false);
  const tab = read(NAMES_TAB);
  ok(tab.includes('该项目未带起名槽位（旧灵感/旧项目），沿用原有流程'));
  ok(tab.includes('if (!data.has_slots) {'));
  const idx = tab.indexOf('if (!data.has_slots)');
  const block = tab.slice(idx, tab.indexOf('\n  }\n', idx) + 4);
  ok(!block.includes('data-adopt-recommended'));
  ok(!block.includes('data-change-batch'));
  ok(!block.includes('data-skip-names'));
});

test('W405-4 已跳过横幅 + 取消跳过（POST skip skipped=false）', () => {
  const resp = normalizeDramaNamesResp({ drama_id: 'd1', has_slots: true, names_skipped: true, slots: SLOTS });
  strictEqual(resp.skipped, true);
  strictEqual(resp.names_skipped, true);
  const tab = read(NAMES_TAB);
  ok(tab.includes('已跳过着名：后续大纲/剧本由模型自行起名，导出不受占位符限制'));
  ok(tab.includes('onClick={() => { void doSkip(false); }}'));
  ok(tab.includes('const doSkip = async (skipped: boolean)'));
  ok(tab.includes('await api.dramaNameSkip(dramaId, skipped);'));
  // skipped 时禁用候选/选名（按钮 title 提示已跳过）
  strictEqual(dramaSlotGenerateDisabled({ ...RES_EMPTY, skipped: true }, RES_EMPTY.slots[0]), true);
  strictEqual(dramaSlotSelectDisabled({ ...RES_EMPTY, skipped: true }, RES_EMPTY.slots[0]), true);
});

test('W405-5 关闭开关 naming_enabled=false：显示提示、禁用生成/换批/选名，台账仍显示', () => {
  const off = normalizeDramaNamesResp({ ...RES_EMPTY, naming_enabled: false, slots: [...RES_EMPTY.slots, { ...SLOTS[1], slot: 'P2', name: '李居素', locked: false }] });
  strictEqual(off.naming_enabled, false);
  strictEqual(dramaSlotGenerateDisabled(off, off.slots[0]), true);
  strictEqual(dramaSlotSelectDisabled(off, off.slots[0]), true);
  strictEqual(dramaSlotLockActionDisabled(off, off.slots[1]), false);
  deepStrictEqual(dramaAdoptTargets(off), []);
  const tab = read(NAMES_TAB);
  ok(tab.includes('起名生成已关闭'));
  ok(tab.includes('已有台账名字仍会显示并用于导出；生成候选、换批与选名已禁用。'));
  ok(tab.includes('data-current-name'));
});

// ---------------- 未选 / 采用推荐名 / 锁定 ----------------
test('W405-6 未选槽位：采用推荐名只在点击后逐个 select，不在挂载时静默写', () => {
  const targets = dramaAdoptTargets(RES_EMPTY);
  deepStrictEqual(targets, [{ slot: 'P1', name: '林葭', label: '待命名·主角（女·古风）' }]);
  const tab = read(NAMES_TAB);
  ok(tab.includes("data-adopt-recommended"));
  ok(tab.includes("{adoptBusy ? `正在采用推荐名（${adoptProgress}）…` : '采用推荐名'}"));
  ok(tab.includes('onClick={() => { void adoptRecommended(); }}'));
  // 没有任何 useEffect 里调用 adoptRecommended / dramaNameSelect（不静默写）
  const effects = tab.match(/useEffect\([\s\S]*?\}, \[[^\]]*\]\);/g) || [];
  ok(effects.length > 0);
  for (const e of effects) {
    ok(!e.includes('adoptRecommended'));
    ok(!e.includes('dramaNameSelect'));
    ok(!e.includes('dramaNameLock'));
    ok(!e.includes('dramaNameSkip'));
  }
  // 未选但锁定/不支持的槽位不进入采用列表
  const lockedEmpty = RES_EMPTY.slots.map(s => ({ ...s, locked: true }));
  deepStrictEqual(dramaAdoptTargets({ ...RES_EMPTY, slots: lockedEmpty }), []);
  const unsupported = RES_EMPTY.slots.map(s => ({ ...s, count_supported: false }));
  deepStrictEqual(dramaAdoptTargets({ ...RES_EMPTY, slots: unsupported }), []);
});

test('W405-7 未选名时锁定不可用并提示；有名字才能锁/解锁', () => {
  strictEqual(dramaSlotLockDisabled(RES_EMPTY.slots[0]), true);
  strictEqual(dramaSlotLockDisabled(RES_EMPTY.slots[1]), false);
  strictEqual(dramaSlotLockActionDisabled(RES_EMPTY, RES_EMPTY.slots[0]), true);
  strictEqual(dramaSlotLockActionDisabled(RES_EMPTY, RES_EMPTY.slots[1]), false);
  const tab = read(NAMES_TAB);
  ok(tab.includes("title={lockDisabled ? '先选定名字再锁定'"));
  ok(tab.includes('disabled={lockDisabled || busy}'));
  ok(tab.includes('await api.dramaNameLock(dramaId, slot.slot, locked);'));
  ok(tab.includes('已锁定：先解锁再更换名字。'));
});

// ---------------- 换批 / count_supported / 错误 ----------------
test('W405-8 换一批用 next_batch；候选不足 409 显示可读错误并保留重试/手填', () => {
  strictEqual(dramaNextBatch(1, { next_batch: 2 }), 2);
  strictEqual(dramaNextBatch(3, { batch: 3 }), 4);
  strictEqual(dramaNextBatch(0, {}), 1);
  const tab = read(NAMES_TAB);
  ok(tab.includes('nextBatch: Number(slot.next_batch ?? 1)'));
  ok(tab.includes('const batch = batchOverride != null ? batchOverride : cur.nextBatch;'));
  ok(tab.includes('await api.dramaNameCandidates(dramaId, slot.slot, batch, 5);'));
  ok(tab.includes('nextBatch: dramaNextBatch(Number(resp.batch ?? batch), resp)'));
  ok(tab.includes('data-candidates-error'));
  ok(tab.includes('重试候选'));
  ok(tab.includes('cand.error'));
  // 手填按钮不受候选失败影响（只看 selectDisabled）
  ok(tab.includes('data-handfill-toggle={slot.slot}'));
  ok(tab.includes('disabled={selectDisabled || busy}'));
  strictEqual(
    dramaNameErrorText({ message: 'HTTP 409: 可用候选不足（要 5 个，当前只能凑出 2 个）' }),
    '可用候选不足（要 5 个，当前只能凑出 2 个）',
  );
  strictEqual(dramaNameErrorText({ body: { detail: { code: 'insufficient_candidates' } } }), '候选不足，请手填或稍后重试');
});

test('W405-9 错误码可读中文：slot_locked / name_conflict / NAME_ASSET_CONFLICT / invalid_name', () => {
  strictEqual(dramaNameErrorText({ body: { detail: { code: 'slot_locked' } } }), '槽位已锁定，请先解锁再改名');
  strictEqual(dramaNameErrorText({ body: { detail: { code: 'name_conflict' } } }), '本项目另一个槽位已使用同名，请换一个名字');
  strictEqual(dramaNameErrorText({ body: { detail: { code: 'NAME_ASSET_CONFLICT' } } }), '资产中存在同名项，请先处理同名资产再改名');
  strictEqual(dramaNameErrorText({ code: 'invalid_name' }), '名字不合法（不能包含 {{ }} 或控制字符）');
  const tab = read(NAMES_TAB);
  ok(tab.includes('dramaNameErrorText(e)'));
  ok(tab.includes('data-slot-error'));
  ok(tab.includes('data-names-error'));
  ok(tab.includes('起名状态读取失败'));
  ok(tab.includes('重试'));
});

test('W405-10 count_supported=false 的槽位禁用候选与选名并显示 warning', () => {
  const item = RES_EMPTY.slots[2];
  strictEqual(item.count_supported, false);
  strictEqual(dramaSlotGenerateDisabled(RES_EMPTY, item), true);
  strictEqual(dramaSlotSelectDisabled(RES_EMPTY, item), true);
  strictEqual(dramaSlotLockDisabled(item), true);
  const tab = read(NAMES_TAB);
  ok(tab.includes('data-count-unsupported'));
  ok(tab.includes("slot.warning || `该槽位 count=${slot.count ?? '?'}，暂不支持多名字`"));
  ok(tab.includes('{!countUnsupported && ('));
  ok(tab.includes("const countUnsupported = slot.count_supported === false;"));
});

// ---------------- 改名确认 ----------------
test('W405-11 改名确认：展示受影响集/镜头，明确不自动替换已生成文本，三选一 resolve', () => {
  const resp = {
    slot: 'P1', name: '林葭', old_name: '林晚', renamed: true, names_version: 1,
    requires_confirm: true,
    affected_episode_ids: ['ep_1', 'ep_2'], affected_shot_ids: [12, 13, 14],
    invalidations: [
      { id: 7, status: 'pending', affected_episode_ids: ['ep_1', 'ep_2'], affected_shot_ids: [12, 13, 14], options: ['keep_all', 'discard_all', 'discard_selected'] },
    ],
  };
  strictEqual(dramaSelectRequiresConfirm(resp), true);
  strictEqual(dramaSelectRequiresConfirm({ slot: 'P1', name: 'a', old_name: null, renamed: false, invalidations: [] }), false);
  const view = renameConfirmView(resp, '待命名·主角（女·古风）');
  ok(view.requiresConfirm);
  deepStrictEqual(view.episodeIds, ['ep_1', 'ep_2']);
  strictEqual(view.shotCount, 3);
  strictEqual(view.message, '改名会让本项目 2 集 / 3 个镜头待处理，不会自动替换已生成文本。');
  strictEqual(view.title, '待命名·主角（女·古风）：林晚 → 林葭');
  deepStrictEqual(view.invalidationIds, [7]);

  // keep_all / discard_all 不带集号
  deepStrictEqual(buildRenameResolveRequests(resp, 'keep_all', [], 'note').requests, [{ id: 7, body: { decision: 'keep_all', note: 'note' } }]);
  deepStrictEqual(buildRenameResolveRequests(resp, 'discard_all', []).requests, [{ id: 7, body: { decision: 'discard_all' } }]);
  // discard_selected 必须选集，且只提交该失效的受影响集
  strictEqual(buildRenameResolveRequests(resp, 'discard_selected', []).ok, false);
  deepStrictEqual(
    buildRenameResolveRequests(resp, 'discard_selected', ['ep_2', 'ep_x']).requests,
    [{ id: 7, body: { decision: 'discard_selected', episode_ids: ['ep_2'] } }],
  );
  // 两条失效各自 resolve
  const two = { ...resp, invalidations: [
    { id: 7, status: 'pending', affected_episode_ids: ['ep_1'], affected_shot_ids: [12] },
    { id: 8, status: 'pending', affected_episode_ids: ['ep_2'], affected_shot_ids: [14] },
  ] };
  strictEqual(buildRenameResolveRequests(two, 'keep_all', []).requests.length, 2);
  // 已处理的不再请求
  const done = { ...resp, invalidations: [{ id: 7, status: 'kept_all' }] };
  strictEqual(buildRenameResolveRequests(done, 'keep_all', []).requests.length, 0);

  const tab = read(NAMES_TAB);
  ok(tab.includes('确认改名影响'));
  ok(tab.includes('view.message'));
  ok(tab.includes('INVALIDATION_DECISIONS.map'));
  ok(tab.includes('api.dramaResolveInvalidation(req.id, req.body)'));
  ok(tab.includes('buildRenameResolveRequests(resp, decision, selectedEps, note)'));
  ok(tab.includes('data-rename-confirm'));
  ok(tab.includes('createPortal(content, document.body)'));
  ok(tab.includes("pendingCount > 0 ? '稍后处理' : '知道了'"));
});

// ---------------- 占位符渲染器 ----------------
test('W405-12 项目文本渲染：已解析→实名 chip，未解析→label chip，不显示原始 {{...}}', () => {
  const names = normalizeDramaNamesResp({
    ...RES_EMPTY,
    slots: [
      { ...SLOTS[0], name: '林葭' },
      SLOTS[1],
    ],
  });
  const chunks = dramaNameChunks('《{{P1}}》在{{SECT1}}凭{{ITEM1}}翻盘，{{P1}}登顶。', names, SLOTS);
  const chips = chunks.filter(c => c.type === 'chip');
  strictEqual(chips.length, 4);
  strictEqual(chips[0].resolved, true);
  strictEqual(chips[0].label, '林葭');
  strictEqual(chips[1].resolved, true);
  strictEqual(chips[1].label, '玉京宗');
  strictEqual(chips[2].resolved, false);
  strictEqual(chips[2].label, '待命名·关键道具');
  strictEqual(chips[3].name, '林葭');
  const plain = chunks.map(c => c.type === 'text' ? c.text : c.label).join('');
  strictEqual(plain, '《林葭》在玉京宗凭待命名·关键道具翻盘，林葭登顶。');
  ok(!plain.includes('{{'));
  // names 未加载/读取失败：回退语义标签（用槽位快照），同样不留花括号
  const fallback = dramaNameChunks('{{P1}} 与 {{SECT1}}', null, SLOTS);
  const fbChips = fallback.filter(c => c.type === 'chip');
  strictEqual(fbChips[0].label, '待命名·主角（女·古风）');
  strictEqual(fbChips[1].label, '待命名·主角阵营（古风）');
  ok(!fallback.map(c => c.text || c.label).join('').includes('{{'));
  // 没有槽位快照时也回退类型标签
  const noSpec = dramaNameChunks('{{P1}}', null, null);
  strictEqual(noSpec[0].label, '待命名·人名');
  // 非法/残留花括号 → 待命名 chip，不留原文
  const invalid = dramaNameChunks('前{{unknown}}后 {{P1', null, null);
  ok(!invalid.map(c => c.text || c.label).join('').includes('{{'));
  ok(invalid.some(c => c.invalid === true && c.label === '待命名'));
});

test('W405-13 渲染器源码：使用共享 chunk 渲染、列表/页头/右栏/总纲均接入', () => {
  const comp = read(NAME_TEXT);
  ok(comp.includes('dramaNameChunks(text, names, fallbackSlots, { useLedgerNames })'));
  ok(comp.includes('useLedgerNames?: boolean'));
  ok(comp.includes('const useLedgerNames = !!data && !(data.skipped || data.names_skipped);'));
  ok(comp.includes('data-drama-name-chip'));
  ok(comp.includes("data-resolved={resolved ? 'true' : 'false'}"));
  ok(comp.includes('useDramaNames(dramaId, { candidates })'));
  ok(!comp.includes('dangerouslySetInnerHTML'));
  const page = read(DRAMA_PAGE);
  ok(page.includes("dramaTextHasToken(p.title)"));
  ok(page.includes("dramaTextHasToken(p.logline)"));
  ok(page.includes('<DramaProjectNameText'));
  const wb = read(WORKBENCH);
  ok(wb.includes('data-project-title'));
  ok(wb.includes('<DramaProjectNameText dramaId={id} text={project.title || \'(未命名)\'} fallbackSlots={projectNameSlots} />'));
  ok(wb.includes('<DramaProjectNameText dramaId={id} text={project.logline} fallbackSlots={projectNameSlots} />'));
  ok(wb.includes('<DramaProjectNameText dramaId={id} text={epDetail.synopsis} fallbackSlots={projectNameSlots} />'));
  ok(wb.includes('nameSlots={projectNameSlots}'));
  const outline = read(OUTLINE);
  ok(outline.includes('fallbackNameSlots={nameSlots}'));
  const inline = read(INLINE);
  ok(inline.includes("targetType === 'project_outline' ? String(targetId) : null"));
  ok(inline.includes('data-name-rendered={f.key}'));
  ok(inline.includes('<DramaNameText text={val} names={namesState.data} fallbackSlots={fallbackNameSlots} useLedgerNames={!namesSkipped} />'));
  ok(inline.includes('含占位符的字段默认按已选名渲染展示；原文保留占位符模板，可点「编辑原文」修改'));
  ok(inline.includes('data-name-rendered-lines={f.key}'));
  ok(inline.includes('data-name-preview-note'));
  ok(inline.includes('已选名读取失败，暂按占位标签显示'));
  ok(inline.includes('返回渲染展示'));
});

test('W405-14 共享 names 请求：同一剧集只发一次（缓存 + 去重 + 订阅更新）', () => {
  const hook = read(NAMES_HOOK);
  ok(hook.includes('const cache = new Map<string, NamesEntry>();'));
  ok(hook.includes('const subscribers = new Map<string, Set<(s: NamesEntry) => void>>();'));
  ok(hook.includes('const inflight = new Map<string, Promise<NamesEntry>>();'));
  ok(hook.includes('if (running && !force) return running;'));
  ok(hook.includes('if (!force && cur?.data && cur.candidates >= candidates && !cur.error) return cur;'));
  ok(hook.includes('if (prev?.data && entry.data && prev.candidates > entry.candidates)'));
  ok(hook.includes('for (const fn of set) fn(next);'));
  // 展示处用 candidates=0 只读；起名标签用 candidates=5
  ok(hook.includes('candidates = Number.isFinite(Number(opts.candidates)) ? Number(opts.candidates) : 0'));
  const inline = read(INLINE);
  ok(inline.includes('{ candidates: 0 }'));
  const tab = read(NAMES_TAB);
  ok(tab.includes('useDramaNames(dramaId, { candidates: 5 })'));
});

test('W405-15 页面结构与无障碍：portal 对话框、必填按钮 label、数据属性、响应式类', () => {
  const tab = read(NAMES_TAB);
  ok(tab.includes('role="dialog" aria-modal="true" aria-label="改名确认"'));
  ok(tab.includes('max-h-[86vh] overflow-y-auto'));
  ok(tab.includes('grid-cols-1 sm:grid-cols-2'));
  ok(tab.includes('min-w-0'));
  ok(tab.includes('data-names-tab'));
  ok(tab.includes('data-name-slot={slot.slot}'));
  ok(tab.includes('data-current-name'));
  ok(tab.includes('data-lock-toggle={slot.slot}'));
  ok(tab.includes('data-select-candidate={cname}'));
  ok(tab.includes('data-handfill-input={slot.slot}'));
  ok(tab.includes('data-handfill-submit={slot.slot}'));
  // 手填/选定失败不假成功：只有 select 成功才清空输入并关闭手填
  ok(tab.includes('const ok = await doSelect(slot, handValue[slot.slot] || \'\');'));
  ok(tab.includes('if (ok) {'));
  // 选名后 reload 刷新 unresolved/available_names/names_version
  ok(tab.includes('await reload();'));
  ok(tab.includes('const reload = async () => {\n    await refresh();'));
});
