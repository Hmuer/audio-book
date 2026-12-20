/**
 * W414 小说起名「重新起名」接一键重抽（W413 后端）。
 * 纯 node：`node --test tests/novel-reroll-w414.test.mjs`
 *
 * 后端契约（verify/novel-names/report.md §8.1）：
 * - POST /api/novel/jobs/{id}/names/reroll  body {confirm:false} → 预览，不写库
 * - POST /api/novel/jobs/{id}/names/reroll  body {confirm:true}  → 落库
 * - changes[{slot,label,old_name,new_name,tier,degraded,dropped_filters,...}]
 * - locked_skipped_slots / unsupported_slots / failed_slots[{slot,code,error}]
 * - no_change=true / naming_enabled=false 时 changes=[]（不写库）
 * - 409 name_conflict / NAME_ASSET_CONFLICT 一个槽位都不写
 */
import { deepStrictEqual, ok, strictEqual } from 'node:assert';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

const NOVEL_LIB = new URL('../src/lib/novelNames.ts', import.meta.url);
const NOVEL_PAGE = new URL('../src/components/NovelPage.tsx', import.meta.url);
const NAMES_TAB = new URL('../src/components/NovelNamesTab.tsx', import.meta.url);
const API = new URL('../src/lib/api.ts', import.meta.url);
const read = u => readFileSync(u, 'utf8');

// ---------------- 镜像 lib/novelNames.ts（W414 新增部分） ----------------
const NOVEL_REROLL_NO_CHANGE_TEXT = '没有可重抽的槽位（都已锁定或没有名字）';
function rerollStrList(v) {
  return Array.isArray(v) ? v.map(x => String(x ?? '').trim()).filter(Boolean) : [];
}
function rerollNumList(v) {
  const out = [];
  for (const x of Array.isArray(v) ? v : []) {
    const n = Number(x);
    if (Number.isFinite(n) && !out.includes(n)) out.push(n);
  }
  return out;
}
function normalizeNovelReroll(raw) {
  const r = raw && typeof raw === 'object' ? raw : {};
  const changes = [];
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
  const failedSlots = [];
  for (const x of Array.isArray(r.failed_slots) ? r.failed_slots : []) {
    if (typeof x === 'string') { if (x.trim()) failedSlots.push({ slot: x.trim(), code: '', error: '' }); continue; }
    if (!x || typeof x !== 'object') continue;
    const slot = String(x.slot ?? '').trim();
    if (!slot) continue;
    failedSlots.push({ slot, code: String(x.code ?? '').trim(), error: String(x.error ?? '').trim() });
  }
  const changes0 = changes;
  return {
    applied: r.applied !== false,
    requiresConfirm: r.requires_confirm === true,
    noChange: r.no_change === true || changes0.length === 0,
    namingEnabled: r.naming_enabled !== false,
    changes: changes0,
    lockedSkipped: rerollStrList(r.locked_skipped_slots),
    unsupportedSlots: rerollStrList(r.unsupported_slots),
    failedSlots,
    chapterIdxs: rerollNumList(r.affected_chapter_idxs),
    outlinePaths: rerollStrList(r.affected_outline_paths),
    updatedCharacters: Array.isArray(r.updated_characters)
      ? r.updated_characters.filter((x) => x && typeof x === 'object').map((x) => ({ id: x.id, name: x.name }))
      : [],
    namesVersion: r.names_version == null || !Number.isFinite(Number(r.names_version)) ? null : Number(r.names_version),
    batch: r.batch == null || !Number.isFinite(Number(r.batch)) ? null : Number(r.batch),
    staleAfterRename: r.stale_after_rename === true,
  };
}
function novelRerollNeedsConfirm(resp) {
  const v = normalizeNovelReroll(resp);
  if (!v.changes.length) return false;
  if (v.applied === false || v.requiresConfirm) return true;
  return false;
}
function novelRerollConfirmedOk(resp) {
  if (!resp || typeof resp !== 'object') return false;
  return resp.applied !== false;
}
function novelRerollNoChangeReason(view) {
  if (!view) return NOVEL_REROLL_NO_CHANGE_TEXT;
  if (!view.namingEnabled) return '起名生成已关闭，无法重抽推荐名';
  if (view.noChange || view.changes.length === 0) return NOVEL_REROLL_NO_CHANGE_TEXT;
  return '';
}
function novelRerollChangesDiffer(a, b) {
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
function slotDisplay(slot, labelOf) {
  const label = String(labelOf ? labelOf(slot) || '' : '').trim();
  return label && label !== slot ? `${label}（${slot}）` : slot;
}
function novelRerollLockedText(view, labelOf) {
  if (!view.lockedSkipped.length) return '';
  return `已锁定未重抽 ${view.lockedSkipped.length} 个：${view.lockedSkipped.map(s => slotDisplay(s, labelOf)).join('、')}`;
}
function novelRerollUnsupportedText(view, labelOf) {
  if (!view.unsupportedSlots.length) return '';
  return `count>1 不参与重抽 ${view.unsupportedSlots.length} 个：${view.unsupportedSlots.map(s => slotDisplay(s, labelOf)).join('、')}`;
}
function novelRerollFailedText(view, labelOf) {
  if (!view.failedSlots.length) return '';
  const items = view.failedSlots.map(f => `${slotDisplay(f.slot, labelOf)}：${f.error || f.code || '候选不足'}`);
  return `以下槽位未能生成新名、保持原名（不会让整次重抽失败）：${items.join('；')}`;
}
function novelRerollImpactMessage(view) {
  return `影响 ${view.chapterIdxs.length} 章、${view.outlinePaths.length} 条大纲；不会自动替换已写正文`;
}
function novelRerollNotice(view, previewDiffered = false) {
  if (!view.changes.length) return NOVEL_REROLL_NO_CHANGE_TEXT;
  const parts = [`重抽已生效：${view.changes.length} 个槽位改名；${novelRerollImpactMessage(view)}`];
  if (view.updatedCharacters.length) parts.push(`已同步 ${view.updatedCharacters.length} 个角色名`);
  if (view.failedSlots.length) parts.push(`${view.failedSlots.length} 个槽位未生成新名、保持原名`);
  if (previewDiffered) parts.push('确认结果与预览不一致，已按本次结果刷新');
  return parts.join('；');
}
// 阶段动作/按钮（与 W408 测试同一镜像口径，W414 改动点）
function novelUnsupportedSlots(resp) {
  if (!resp) return [];
  const seen = new Set();
  const out = [];
  const push = (v) => {
    const s = String(v ?? '').trim();
    if (s && !seen.has(s)) { seen.add(s); out.push(s); }
  };
  for (const s of resp.unsupported_slots || []) push(s);
  for (const s of resp.slots || []) if (s.count_supported === false) push(s.slot);
  return out;
}
function novelNameableSlots(resp) {
  return (resp?.slots || []).filter(s => s.count_supported !== false);
}
function novelActionableUnresolved(resp) {
  return novelNameableSlots(resp).filter(s => !String(s.name ?? '').trim());
}
// W417：未命名只算可命名槽位；旧后端 unresolved_slots 混入 count>1 也过滤掉
function novelUnresolvedSlots(resp) {
  if (!resp) return [];
  const unsupported = new Set(novelUnsupportedSlots(resp));
  const bySlot = new Map((resp.slots || []).map(s => [s.slot, s]));
  const fromField = (resp.unresolved_slots || [])
    .map(x => String(x ?? '').trim())
    .filter(s => s && !unsupported.has(s) && bySlot.get(s)?.count_supported !== false);
  if (fromField.length) return Array.from(new Set(fromField));
  return (resp.slots || [])
    .filter(s => s.count_supported !== false && !unsupported.has(s.slot) && !String(s.name ?? '').trim())
    .map(s => s.slot);
}
function novelNamedCount(resp) {
  return novelNameableSlots(resp).filter(s => String(s.name ?? '').trim()).length;
}
function novelNamesDone(resp) {
  if (!resp) return false;
  if (!resp.has_slots) return true;
  if (resp.skipped || resp.names_skipped) return true;
  if (!novelNameableSlots(resp).length) return true;
  return novelActionableUnresolved(resp).length === 0;
}
function novelNamesAction(resp) {
  if (!resp || !resp.has_slots || !resp.naming_enabled) return 'none';
  const nameable = novelNameableSlots(resp);
  if (!nameable.length) return 'none';
  if (resp.skipped || resp.names_skipped) return 'reroll';
  const named = nameable.filter(s => String(s.name ?? '').trim()).length;
  if (named === 0) return 'fill';
  if (novelActionableUnresolved(resp).length > 0) return 'fill';
  return 'reroll';
}
function novelStageButtonLabel(resp) {
  const nameable = novelNameableSlots(resp);
  const named = nameable.filter(s => String(s.name ?? '').trim()).length;
  const unresolved = novelActionableUnresolved(resp).length;
  if (named === 0) return '生成推荐名';
  if (resp?.skipped || resp?.names_skipped) return '重新起名';
  if (unresolved > 0) return '补齐推荐名';
  return '重新起名';
}

const SLOTS_FULL = [
  { slot: 'P1', kind: 'P', label: '待命名·主角（女·古风）', name: '沈砚舟' },
  { slot: 'SECT1', kind: 'SECT', label: '待命名·宗门/门派', name: '玉京宗' },
  { slot: 'P2', kind: 'P', label: '待命名·主角·配角（男）', name: '顾长风' },
];
const RES_FULL = { has_slots: true, naming_enabled: true, skipped: false, names_skipped: false, slots: SLOTS_FULL, unresolved_slots: [] };
const RES_EMPTY = { ...RES_FULL, slots: SLOTS_FULL.map(s => ({ ...s, name: null })), unresolved_slots: ['P1', 'SECT1', 'P2'] };
const RES_PARTIAL = { ...RES_FULL, slots: [{ ...SLOTS_FULL[0] }, { ...SLOTS_FULL[1], name: null }, { ...SLOTS_FULL[2], name: null }], unresolved_slots: ['SECT1', 'P2'] };
const RES_SKIPPED = { ...RES_FULL, skipped: true, names_skipped: true };
// 真实任务常见：count>1 槽位（ITEM1）没有名字且不参与起名；支持槽位都已有名字 → 仍应可「重新起名」
const RES_WITH_UNSUPPORTED = {
  ...RES_FULL,
  slots: [...SLOTS_FULL, { slot: 'ITEM1', kind: 'ITEM', label: '待命名·关键道具', name: null, count: 2, count_supported: false }],
  unresolved_slots: ['ITEM1'],
  unsupported_slots: ['ITEM1'],
};

const PREVIEW = {
  applied: false, requires_confirm: true, batch: 0, names_version: 0,
  changes: [
    {
      slot: 'P1', kind: 'P', kind_label: '主角', label: '待命名·主角（女·古风）',
      role: 'protagonist', role_label: '主角', old_name: '沈砚舟', new_name: '陆子虞',
      tier: 'full', degraded: false, dropped_filters: [],
      affected_chapter_idxs: [1], affected_outline_paths: ['第1卷/第1章'],
    },
    {
      slot: 'SECT1', kind: 'SECT', kind_label: '宗门/门派', label: '待命名·宗门/门派',
      role: 'protagonist_faction', role_label: '主角阵营', old_name: '玉京宗', new_name: '太玄门',
      tier: 'relax_era', degraded: true, dropped_filters: ['era'],
      affected_chapter_idxs: [], affected_outline_paths: [],
    },
  ],
  locked_skipped_slots: ['P2'],
  unsupported_slots: ['ITEM1'],
  failed_slots: [{ slot: 'PLACE1', code: '', error: 'no_candidate' }],
  affected_chapter_idxs: [1, 3],
  affected_outline_paths: ['第1卷/第1章', '第1卷/第2章'],
  updated_characters: [],
  invalidations: [],
  no_change: false,
  naming_enabled: true,
  stale_after_rename: false,
};
const APPLIED = {
  ...PREVIEW, applied: true, requires_confirm: false, names_version: 1,
  updated_characters: [{ id: 2, name: '陆子虞' }],
  stale_after_rename: true,
  changes: PREVIEW.changes.map(c => ({ ...c })),
};
const labelOf = (slot) => ({ P1: '待命名·主角（女·古风）', SECT1: '待命名·宗门/门派', P2: '待命名·主角·配角（男）', ITEM1: '待命名·法宝/道具', PLACE1: '待命名·核心场景' }[slot] || slot);

// ---------------- 1. 阶段动作与按钮文案 ----------------
test('W414-1 阶段动作判定：没生成过/仍有未命名→fill 补齐；全部已定名或已跳过→reroll 两段式', () => {
  strictEqual(novelNamesAction(RES_EMPTY), 'fill');
  strictEqual(novelNamesAction(RES_PARTIAL), 'fill');
  strictEqual(novelNamesAction(RES_FULL), 'reroll');
  strictEqual(novelNamesAction(RES_SKIPPED), 'reroll');
  strictEqual(novelNamesAction({ ...RES_FULL, has_slots: false }), 'none');
  strictEqual(novelNamesAction({ ...RES_FULL, naming_enabled: false }), 'none');
  strictEqual(novelNamesAction(null), 'none');
  // count>1 槽位不算「未命名」，否则永远走不到 reroll
  strictEqual(novelNamesAction(RES_WITH_UNSUPPORTED), 'reroll');
  strictEqual(novelStageButtonLabel(RES_WITH_UNSUPPORTED), '重新起名');
  strictEqual(novelNamesAction({ ...RES_WITH_UNSUPPORTED, slots: [{ slot: 'ITEM1', kind: 'ITEM', name: null, count: 2, count_supported: false }], unresolved_slots: ['ITEM1'] }), 'none');
  strictEqual(novelNamesAction({ ...RES_FULL, slots: [{ ...SLOTS_FULL[0], name: null }, { ...SLOTS_FULL[1], count: 2, count_supported: false, name: null }], unresolved_slots: ['P1', 'SECT1'] }), 'fill');
  strictEqual(novelStageButtonLabel(RES_EMPTY), '生成推荐名');
  strictEqual(novelStageButtonLabel(RES_PARTIAL), '补齐推荐名');
  strictEqual(novelStageButtonLabel(RES_FULL), '重新起名');
  strictEqual(novelStageButtonLabel(RES_SKIPPED), '重新起名');
  const lib = read(NOVEL_LIB);
  ok(lib.includes("export type NovelNamesAction = 'none' | 'fill' | 'reroll';"));
  ok(lib.includes("if (named === 0) return '生成推荐名';"));
  ok(lib.includes("if (unresolved > 0) return '补齐推荐名';"));
  ok(!lib.includes("return '重新生成'"));
  ok(lib.includes('export function novelNameableSlots(resp: NovelNamesResp | null | undefined): NovelNameSlot[]'));
  ok(lib.includes("return (resp?.slots || []).filter(s => s.count_supported !== false);"));
  const tab = read(NAMES_TAB);
  ok(tab.includes('const stageLabel = novelStageButtonLabel(data);'));
  ok(tab.includes('const stageAction = novelNamesAction(data);'));
  ok(tab.includes("disabled={stageBusy || skipBusy || adoptBusy || stageAction === 'none'}"));
});

// ---------------- 2. 预览 → 确认 双调用 ----------------
test('W414-2 reroll 预览→确认双调用：先 {confirm:false} 弹框，点「确定重抽」才 {confirm:true}；取消不发', () => {
  const view = normalizeNovelReroll(PREVIEW);
  strictEqual(view.applied, false);
  strictEqual(view.requiresConfirm, true);
  strictEqual(view.changes.length, 2);
  strictEqual(novelRerollNeedsConfirm(PREVIEW), true);
  strictEqual(novelRerollNeedsConfirm(APPLIED), false);
  strictEqual(novelRerollConfirmedOk(PREVIEW), false);
  strictEqual(novelRerollConfirmedOk(APPLIED), true);
  strictEqual(view.batch, 0);
  strictEqual(view.namesVersion, 0);
  const appliedView = normalizeNovelReroll(APPLIED);
  strictEqual(appliedView.applied, true);
  strictEqual(appliedView.namesVersion, 1);
  strictEqual(appliedView.changes[0].new_name, '陆子虞');

  const api = read(API);
  ok(api.includes('novelNameReroll: (jobId: string, confirm = false) =>'));
  ok(api.includes('`/api/novel/jobs/${encodeURIComponent(jobId)}/names/reroll`'));
  ok(api.includes('body: JSON.stringify({ confirm: confirm === true })'));
  const page = read(NOVEL_PAGE);
  ok(page.includes('const startReroll = async () => {'));
  ok(page.includes('const confirmReroll = async () => {'));
  const startIdx = page.indexOf('const startReroll = async () => {');
  const confirmIdx = page.indexOf('const confirmReroll = async () => {');
  const previewCall = page.indexOf('api.novelNameReroll(jobId, false)');
  const confirmCall = page.indexOf('api.novelNameReroll(jobId, true)');
  ok(startIdx >= 0 && confirmIdx > startIdx);
  ok(previewCall > startIdx && previewCall < confirmIdx, '预览请求只在 startReroll 里发');
  ok(confirmCall > confirmIdx, '确认请求只在 confirmReroll 里发');
  // 预览结果只 setReroll 打开模态；取消只关不发
  ok(page.includes('setRerollSkipped(namesSkipped);'));
  ok(page.includes('setReroll(view);'));
  ok(page.includes("onCancel={() => { if (!rerollBusy) { setReroll(null); setRerollError(''); } }}"));
  ok(page.includes('data-reroll-cancel'));
  ok(page.includes("data-reroll-confirm-button onClick={() => { void onConfirm(); }}"));
  ok(page.includes("{busy ? '提交中…' : '确定重抽'}"));
  // 确认前不穿插其它写操作：预览处理里没有 refresh/doAct 以外的写；确认框是模态
  const startBlock = page.slice(startIdx, confirmIdx);
  ok(!startBlock.includes('api.novelStage'));
  ok(!startBlock.includes("doAct('names'"));
  ok(startBlock.includes("push('info', reason === NOVEL_REROLL_NO_CHANGE_TEXT ? '没有可重抽的槽位' : '无法重抽'"));
});

// ---------------- 3. changes 列表渲染（旧名 → 新名 / 降级） ----------------
test('W414-3 确认框列出每个槽位「旧名 → 新名」与降级信息', () => {
  const view = normalizeNovelReroll(PREVIEW);
  deepStrictEqual(view.changes.map(c => [c.slot, c.old_name, c.new_name]), [
    ['P1', '沈砚舟', '陆子虞'],
    ['SECT1', '玉京宗', '太玄门'],
  ]);
  strictEqual(view.changes[1].degraded, true);
  deepStrictEqual(view.changes[1].dropped_filters, ['era']);
  // 首次重抽（old_name=null）在 UI 显示「待命名」
  const first = normalizeNovelReroll({ ...PREVIEW, changes: [{ ...PREVIEW.changes[0], old_name: null, new_name: '苏晚' }] });
  strictEqual(first.changes[0].old_name, '');
  strictEqual(first.changes[0].new_name, '苏晚');
  const page = read(NOVEL_PAGE);
  ok(page.includes('data-reroll-change={c.slot}'));
  ok(page.includes('data-reroll-old={c.old_name}>{c.old_name || \'待命名\'}'));
  ok(page.includes('data-reroll-new={c.new_name}>{c.new_name}'));
  ok(page.includes('>→<'));
  ok(page.includes('已降级{c.dropped_filters.length ? `：放弃 ${c.dropped_filters.join(\'/\')}` : \'\'}'));
  ok(page.includes('将重抽 {view.changes.length} 个未锁定槽位；锁定、count&gt;1 与未能生成的槽位保持原名。'));
});

// ---------------- 4. 锁定未动 / count>1 / 失败槽位提示 ----------------
test('W414-4 显示锁定未重抽数量/列表、count>1 不参与、failed_slots 保持原名不拖死整次', () => {
  const view = normalizeNovelReroll(PREVIEW);
  deepStrictEqual(view.lockedSkipped, ['P2']);
  deepStrictEqual(view.unsupportedSlots, ['ITEM1']);
  deepStrictEqual(view.failedSlots, [{ slot: 'PLACE1', code: '', error: 'no_candidate' }]);
  strictEqual(novelRerollLockedText(view, labelOf), '已锁定未重抽 1 个：待命名·主角·配角（男）（P2）');
  strictEqual(novelRerollUnsupportedText(view, labelOf), 'count>1 不参与重抽 1 个：待命名·法宝/道具（ITEM1）');
  strictEqual(
    novelRerollFailedText(view, labelOf),
    '以下槽位未能生成新名、保持原名（不会让整次重抽失败）：待命名·核心场景（PLACE1）：no_candidate',
  );
  strictEqual(novelRerollLockedText(normalizeNovelReroll({ ...PREVIEW, locked_skipped_slots: [] })), '');
  const page = read(NOVEL_PAGE);
  ok(page.includes('data-reroll-locked'));
  ok(page.includes('data-reroll-unsupported'));
  ok(page.includes('data-reroll-failed'));
  ok(page.includes('{lockedText}'));
  ok(page.includes('{failedText}'));
  // 生效提示包含失败槽位数量，不报「全部成功」
  const notice = novelRerollNotice(normalizeNovelReroll(APPLIED));
  ok(notice.includes('重抽已生效：2 个槽位改名'));
  ok(notice.includes('影响 2 章、2 条大纲；不会自动替换已写正文'));
  ok(notice.includes('已同步 1 个角色名'));
  ok(notice.includes('1 个槽位未生成新名、保持原名'));
});

// ---------------- 5. no_change / 关闭提示 ----------------
test('W414-5 no_change 提示「没有可重抽的槽位（都已锁定或没有名字）」且不弹确认框', () => {
  const noop = normalizeNovelReroll({
    applied: true, requires_confirm: false, changes: [], locked_skipped_slots: ['P1', 'P2'],
    no_change: true, naming_enabled: true,
  });
  strictEqual(noop.noChange, true);
  strictEqual(noop.changes.length, 0);
  strictEqual(novelRerollNoChangeReason(noop), NOVEL_REROLL_NO_CHANGE_TEXT);
  strictEqual(novelRerollNeedsConfirm({ applied: true, changes: [], no_change: true }), false);
  strictEqual(novelRerollConfirmedOk({ applied: true, changes: [], no_change: true }), true);
  const disabled = normalizeNovelReroll({ applied: true, changes: [], naming_enabled: false });
  strictEqual(novelRerollNoChangeReason(disabled), '起名生成已关闭，无法重抽推荐名');
  const withChanges = normalizeNovelReroll(PREVIEW);
  strictEqual(novelRerollNoChangeReason(withChanges), '');
  // 有锁定槽时 no_change 提示带上锁定列表
  ok(novelRerollLockedText(noop).includes('已锁定未重抽 2 个：P1、P2'));
  const page = read(NOVEL_PAGE);
  const startIdx = page.indexOf('const startReroll = async () => {');
  const confirmIdx = page.indexOf('const confirmReroll = async () => {');
  const startBlock = page.slice(startIdx, confirmIdx);
  ok(startBlock.includes('const reason = novelRerollNoChangeReason(view);'));
  ok(startBlock.indexOf('if (reason) {') < startBlock.indexOf('setReroll(view);'), '无变化先 return，不弹框');
  ok(startBlock.includes("push('info', reason === NOVEL_REROLL_NO_CHANGE_TEXT ? '没有可重抽的槽位' : '无法重抽'"));
  ok(startBlock.includes('novelRerollLockedText(view, rerollSlotLabel)'));
  const lib = read(NOVEL_LIB);
  ok(lib.includes("export const NOVEL_REROLL_NO_CHANGE_TEXT = '没有可重抽的槽位（都已锁定或没有名字）';"));
});

// ---------------- 6. 不再先调 stage/names ----------------
test('W414-6 「重新起名」不先调 POST /stage/names；只有补齐路径才调 stage/names', () => {
  const page = read(NOVEL_PAGE);
  const fnIdx = page.indexOf('const runNamesStage = () => {');
  const fnEnd = page.indexOf('\n  };\n', fnIdx) + 6;
  const block = page.slice(fnIdx, fnEnd);
  ok(block.includes("if (namesAction === 'reroll') {\n      void startReroll();\n      return;\n    }"));
  // reroll 分支在 setDlg / doAct('names') 之前并直接 return
  const rerollIdx = block.indexOf("if (namesAction === 'reroll') {");
  const setDlgIdx = block.indexOf('setDlg({');
  const doActIdx = block.indexOf("doAct('names'");
  ok(rerollIdx >= 0 && setDlgIdx > rerollIdx && doActIdx > rerollIdx);
  strictEqual(block.indexOf('void startReroll();') < block.indexOf('setDlg({'), true);
  // startReroll / confirmReroll 内不调用 stage
  const startIdx = page.indexOf('const startReroll = async () => {');
  const endIdx = page.indexOf('const runNamesStage = () => {');
  const rerollCode = page.slice(startIdx, endIdx);
  ok(!rerollCode.includes('api.novelStage'));
  ok(!rerollCode.includes('doAct('));
  // stage/names 只在补齐路径出现一次
  strictEqual(page.split("await doAct('names', undefined, label);").length - 1, 1);
  const tab = read(NAMES_TAB);
  ok(tab.includes('onClick={onRunStage}>'));
  ok(tab.includes("stageAction === 'reroll' ? '重新抽取未锁定槽位：先预览旧名→新名，确认后才生效'"));
});

// ---------------- 7. 错误态 ----------------
test('W414-7 重抽错误态：预览/确认失败给可读中文并刷新；确认 applied=false 不当成功', () => {
  strictEqual(novelRerollConfirmedOk({ applied: false, requires_confirm: true }), false);
  strictEqual(novelRerollConfirmedOk({ applied: false, changes: [] }), false);
  strictEqual(novelRerollConfirmedOk(null), false);
  const page = read(NOVEL_PAGE);
  ok(page.includes("setRerollError('后端未确认重抽生效，请稍后重试');"));
  ok(page.includes('setRerollError(msg);'));
  ok(page.includes("push('error', '重抽预览失败', msg);"));
  ok(page.includes("push('error', '重新起名失败', msg);"));
  ok(page.includes('data-reroll-error'));
  // 出错时刷新 names 与详情
  const confirmIdx = page.indexOf('const confirmReroll = async () => {');
  const endIdx = page.indexOf('const runNamesStage = () => {');
  const confirmCode = page.slice(confirmIdx, endIdx);
  ok(confirmCode.includes('void namesState.refresh({ candidates: 5 });'));
  ok(confirmCode.includes('void loadDetail();'));
  // 错误码中文映射保留（409 name_conflict / NAME_ASSET_CONFLICT）
  const lib = read(NOVEL_LIB);
  ok(lib.includes("name_conflict: '本书已有同名角色或同名槽位，请换一个名字'"));
  ok(lib.includes("NAME_ASSET_CONFLICT: '本书已有同名角色，请先处理同名角色再改名'"));
  ok(lib.includes('export function novelNameErrorText(e: unknown): string {'));
  // api 默认传 confirm:false，非 true 一律 false
  const api = read(API);
  ok(api.includes('confirm: confirm === true'));
});

// ---------------- 8. 跳过状态下重新起名 ----------------
test('W414-8 names_skipped=true 时可点「重新起名」，确认框提示会恢复使用新名字', () => {
  strictEqual(novelNamesAction(RES_SKIPPED), 'reroll');
  strictEqual(novelStageButtonLabel(RES_SKIPPED), '重新起名');
  const tab = read(NAMES_TAB);
  ok(!tab.includes('disabled={stageBusy || skipBusy || adoptBusy || skipped}'));
  ok(tab.includes("skipped ? '已跳过着名：重新起名会恢复使用新名字'"));
  const page = read(NOVEL_PAGE);
  ok(page.includes('setRerollSkipped(namesSkipped);'));
  ok(page.includes('skipped={rerollSkipped}'));
  ok(page.includes('当前已跳过着名：确认后会恢复使用新名字（取消跳过状态）。'));
  ok(page.includes('data-reroll-skipped-hint'));
  // 跳过后不再被 runNamesStage 的「先取消跳过」挡住 reroll 分支
  const fnIdx = page.indexOf('const runNamesStage = () => {');
  const fnEnd = page.indexOf('\n  };\n', fnIdx) + 6;
  const block = page.slice(fnIdx, fnEnd);
  ok(block.indexOf("if (namesAction === 'reroll') {") < block.indexOf("if (namesSkipped) {"));
  // 确认成功后刷新会拿到后端清 skipped 的新状态
  ok(page.includes('await namesState.refresh({ candidates: 5 });'));
});

// ---------------- 9. 确认结果与预览不一致 ----------------
test('W414-9 同版本预览与确认一致；跨版本名字不同则按确认结果刷新并提示', () => {
  const pre = normalizeNovelReroll(PREVIEW).changes;
  const app = normalizeNovelReroll(APPLIED).changes;
  strictEqual(novelRerollChangesDiffer(pre, app), false);
  const other = normalizeNovelReroll({
    ...APPLIED,
    changes: [{ ...APPLIED.changes[0], new_name: '苏晚' }, APPLIED.changes[1]],
  });
  strictEqual(novelRerollChangesDiffer(pre, other.changes), true);
  const notice = novelRerollNotice(other, true);
  ok(notice.includes('确认结果与预览不一致，已按本次结果刷新'));
  // 槽位数量不同也算不一致
  strictEqual(novelRerollChangesDiffer(pre, app.slice(0, 1)), true);
  strictEqual(novelRerollNotice(normalizeNovelReroll({ ...APPLIED, changes: [] })), NOVEL_REROLL_NO_CHANGE_TEXT);
  const page = read(NOVEL_PAGE);
  const confirmIdx = page.indexOf('const confirmReroll = async () => {');
  const endIdx = page.indexOf('const runNamesStage = () => {');
  const code = page.slice(confirmIdx, endIdx);
  ok(code.includes('const differed = novelRerollChangesDiffer(preview.changes, view.changes);'));
  ok(code.includes('push(\'success\', \'重新起名已生效\', novelRerollNotice(view, differed));'));
  ok(code.includes('void loadPayload();'));
});

// ---------------- 10. 模态/刷新/页面占位符同步 ----------------
test('W414-10 确认框为 portal 模态；确认后刷新 names/详情/payload（占位符随 names_version 重渲染）', () => {
  const page = read(NOVEL_PAGE);
  ok(page.includes('function NovelRerollDialog({'));
  ok(page.includes('role="dialog" aria-modal="true" aria-label="确认重新起名" data-novel-reroll-confirm'));
  ok(page.includes('return createPortal(content, document.body);'));
  ok(page.includes('max-h-[86vh] overflow-y-auto'));
  ok(page.includes('data-reroll-changes'));
  ok(page.includes('data-reroll-impact'));
  ok(page.includes('data-affected-chapters'));
  ok(page.includes('data-affected-outline'));
  ok(page.includes('{novelRerollImpactMessage(view)}'));
  const confirmIdx = page.indexOf('const confirmReroll = async () => {');
  const endIdx = page.indexOf('const runNamesStage = () => {');
  const code = page.slice(confirmIdx, endIdx);
  ok(code.includes('await namesState.refresh({ candidates: 5 });'));
  ok(code.includes('void loadDetail();'));
  ok(code.includes('void loadPayload();'));
  ok(page.includes('setReroll(view);'));
  // 刷新 key 含 names_version，起名面板与占位符渲染会随重抽更新
  ok(page.includes('job.names_version ?? 0, job.names_skipped ? 1 : 0'));
  ok(page.includes('namesState.data?.names_version ?? 0'));
  // 确认框取消按钮 disabled 条件、Escape 关闭需在未提交时
  ok(page.includes('disabled={busy}\n            data-reroll-cancel'));
  ok(page.includes("onCancel={() => { if (!rerollBusy) { setReroll(null); setRerollError(''); } }}"));
});

// ---------------- W417：未命名口径对齐 + count>1 单列 ----------------
const ITEM_UNSUPPORTED = { slot: 'ITEM1', kind: 'ITEM', label: '待命名·关键道具', name: null, count: 2, count_supported: false };
const MIXED_OLD_BACKEND = {
  has_slots: true, naming_enabled: true, skipped: false, names_skipped: false, names_version: 1,
  slots: [
    { ...SLOTS_FULL[0] }, { ...SLOTS_FULL[1] },
    { slot: 'PLACE1', kind: 'PLACE', label: '待命名·核心场景（古风）', name: null, count: 1, count_supported: true },
    { ...SLOTS_FULL[2] }, ITEM_UNSUPPORTED,
  ],
  // 旧后端口径：把 count>1 槽位也塞进 unresolved_slots
  unresolved_slots: ['PLACE1', 'ITEM1'],
  unsupported_slots: ['ITEM1'],
};
const ALL_NAMED_OLD_BACKEND = {
  ...MIXED_OLD_BACKEND,
  slots: MIXED_OLD_BACKEND.slots.map(s => (s.slot === 'PLACE1' ? { ...s, name: '青州城' } : s)),
  unresolved_slots: ['ITEM1'],
};

test('W417-1 未命名只算可命名槽位：旧后端 unresolved_slots 混入 count>1 也过滤；字段缺失兜底同样排除', () => {
  deepStrictEqual(novelUnresolvedSlots(MIXED_OLD_BACKEND), ['PLACE1']);
  deepStrictEqual(novelUnresolvedSlots(ALL_NAMED_OLD_BACKEND), []);
  // 旧后端字段缺失 → 从 slots 推断，count>1 不算未命名
  const noField = { ...MIXED_OLD_BACKEND, unresolved_slots: [] };
  deepStrictEqual(novelUnresolvedSlots(noField), ['PLACE1']);
  const noFieldAllNamed = { ...ALL_NAMED_OLD_BACKEND, unresolved_slots: [] };
  deepStrictEqual(novelUnresolvedSlots(noFieldAllNamed), []);
  // 字段里只有 count>1 槽位时，回退到 slots 推断而不是返回 ['ITEM1']
  deepStrictEqual(novelUnresolvedSlots({ ...MIXED_OLD_BACKEND, unresolved_slots: ['ITEM1'] }), ['PLACE1']);
  // namedCount 只算可命名槽位：已有名字的 count>1 槽位也不计入
  const unsupportedNamed = { ...ALL_NAMED_OLD_BACKEND, slots: ALL_NAMED_OLD_BACKEND.slots.map(s => (s.slot === 'ITEM1' ? { ...s, name: '玄铁令' } : s)) };
  strictEqual(novelNamedCount(unsupportedNamed), 4);
  strictEqual(novelNamedCount(MIXED_OLD_BACKEND), 3);
  strictEqual(novelNamedCount(ALL_NAMED_OLD_BACKEND), 4);
  const lib = read(NOVEL_LIB);
  ok(lib.includes('export function novelUnresolvedSlots(resp: NovelNamesResp | null | undefined): string[] {'));
  ok(lib.includes('filter(s => s && !unsupported.has(s) && bySlot.get(s)?.count_supported !== false);'));
  ok(lib.includes("filter(s => s.count_supported !== false && !unsupported.has(s.slot) && !String(s.name ?? '').trim())"));
  ok(lib.includes('return novelNameableSlots(resp).filter(s => String(s.name ?? \'\').trim()).length;'));
});

test('W417-2 unsupported 单列：优先 unsupported_slots，字段缺失回退 count_supported===false，去重', () => {
  deepStrictEqual(novelUnsupportedSlots(ALL_NAMED_OLD_BACKEND), ['ITEM1']);
  deepStrictEqual(novelUnsupportedSlots({ ...ALL_NAMED_OLD_BACKEND, unsupported_slots: [] }), ['ITEM1']);
  deepStrictEqual(novelUnsupportedSlots(MIXED_OLD_BACKEND), ['ITEM1']);
  // 重复不重复列
  deepStrictEqual(novelUnsupportedSlots({ ...MIXED_OLD_BACKEND, unsupported_slots: ['ITEM1', 'ITEM1'] }), ['ITEM1']);
  deepStrictEqual(novelUnsupportedSlots(RES_FULL), []);
  const lib = read(NOVEL_LIB);
  ok(lib.includes('export function novelUnsupportedSlots(resp: NovelNamesResp | null | undefined): string[] {'));
  ok(lib.includes('for (const s of resp.unsupported_slots || []) push(s);'));
  ok(lib.includes('for (const s of resp.slots || []) if (s.count_supported === false) push(s.slot);'));
});

test('W417-3 起名面板摘要：已命名/未命名用可命名口径，count>1 另起标签且不混入未命名', () => {
  // 1 个可命名未命名 + 1 个 count>1（mock 场景）：未命名 1、不支持 1、按钮「补齐推荐名」
  deepStrictEqual(novelUnresolvedSlots(MIXED_OLD_BACKEND), ['PLACE1']);
  deepStrictEqual(novelUnsupportedSlots(MIXED_OLD_BACKEND), ['ITEM1']);
  strictEqual(novelNamedCount(MIXED_OLD_BACKEND), 3);
  strictEqual(novelNamesAction(MIXED_OLD_BACKEND), 'fill');
  strictEqual(novelStageButtonLabel(MIXED_OLD_BACKEND), '补齐推荐名');
  // 全部可命名已定名 + 1 个 count>1：未命名 0、不支持 1、按钮「重新起名」
  deepStrictEqual(novelUnresolvedSlots(ALL_NAMED_OLD_BACKEND), []);
  deepStrictEqual(novelUnsupportedSlots(ALL_NAMED_OLD_BACKEND), ['ITEM1']);
  strictEqual(novelNamedCount(ALL_NAMED_OLD_BACKEND), 4);
  strictEqual(novelNamesAction(ALL_NAMED_OLD_BACKEND), 'reroll');
  strictEqual(novelStageButtonLabel(ALL_NAMED_OLD_BACKEND), '重新起名');

  const tab = read(NAMES_TAB);
  ok(tab.includes('const unresolved = novelUnresolvedSlots(data);'));
  ok(tab.includes('const unsupported = novelUnsupportedSlots(data);'));
  ok(tab.includes('const namedCount = novelNamedCount(data);'));
  ok(tab.includes('<span>· 已命名 {namedCount}</span>'));
  // W420：保留摘要「未命名 Y」一处，去掉重复的「还有 N 个未命名」chip
  ok(tab.includes("<span data-novel-names-unresolved={unresolved.length > 0 ? '' : undefined}>· 未命名 {unresolved.length}</span>"));
  ok(!tab.includes('还有 {unresolved.length} 个未命名'));
  ok(!tab.includes('还有 {'));
  ok(!tab.includes('slots.filter(s => String(s.name ?? \'\').trim()).length'));
  ok(tab.includes('data-novel-names-unsupported'));
  ok(tab.includes('不支持多名字槽位（count&gt;1）：{unsupported.length} 个，已跳过'));
  // count>1 标签在摘要行之后单独一块，不进入未命名 chip
  ok(tab.indexOf('data-novel-names-unsupported') > tab.indexOf('data-novel-names-summary'));
  // 「采用推荐名」只在有可命名未命名槽位时出现（count>1 不再撑出禁用按钮）
  ok(tab.includes('{unresolved.length > 0 && data.naming_enabled && !skipped && ('));
  // 行内 count_supported=false 的说明保持
  ok(tab.includes('const countUnsupported = slot.count_supported === false;'));
  ok(tab.includes('{slot.warning || `该槽位 count=${slot.count ?? \'?\'}，暂不支持多名字`}'));
});

test('W417-4 novelNamesDone 与可命名槽位同口径：count>1 不阻塞起名完成', () => {
  // 全部可命名已定名，只差 count>1（旧后端 unresolved_slots=['ITEM1']）→ 起名完成
  strictEqual(novelNamesDone(ALL_NAMED_OLD_BACKEND), true);
  strictEqual(novelNamesDone({ ...ALL_NAMED_OLD_BACKEND, unresolved_slots: [] }), true);
  // 有可命名未命名 → 未完成
  strictEqual(novelNamesDone(MIXED_OLD_BACKEND), false);
  // 只有 count>1 槽位 → 视为完成
  strictEqual(novelNamesDone({ has_slots: true, naming_enabled: true, slots: [ITEM_UNSUPPORTED], unresolved_slots: ['ITEM1'], unsupported_slots: ['ITEM1'] }), true);
  // 无槽位 / 跳过 仍为完成
  strictEqual(novelNamesDone({ has_slots: false, slots: [] }), true);
  strictEqual(novelNamesDone({ ...MIXED_OLD_BACKEND, skipped: true }), true);
  const lib = read(NOVEL_LIB);
  ok(lib.includes('if (!novelNameableSlots(resp).length) return true;'));
  ok(lib.includes('return novelActionableUnresolved(resp).length === 0;'));
});

// ---------------- W420：时间线「② 起名」节点状态 + 摘要去重 ----------------
function novelNamesStepView(resp, opts = {}) {
  if (resp) {
    if (!resp.has_slots) return { state: 'skipped', title: '旧任务未带槽位，跳过起名', legacy: true };
    if (resp.skipped || resp.names_skipped) return { state: 'done', title: '已跳过着名', legacy: false };
    if (novelNamesDone(resp)) return { state: 'done', title: '起名已完成', legacy: false };
    const left = novelActionableUnresolved(resp).length;
    return { state: 'active', title: left > 0 ? `还有 ${left} 个槽位待命名` : '起名尚未完成', legacy: false };
  }
  if (opts.hasSlots === false) return { state: 'skipped', title: '旧任务未带槽位，跳过起名', legacy: true };
  return {
    state: 'pending',
    title: opts.error ? '起名状态暂不可用' : (opts.loading === false ? '起名状态待确认' : '起名状态读取中…'),
    legacy: false,
  };
}
const RES_LEGACY_NO_SLOTS = {
  novel_job_id: 'old', naming_enabled: true, has_slots: false, skipped: false, names_skipped: false,
  names_version: 0, slots: [], unresolved_slots: [], unsupported_slots: [],
};

test('W420-1 时间线「② 起名」节点四态：已定名/已跳过→done；仍有未命名→active；旧任务无槽位→灰色 skipped；加载中→中性 pending', () => {
  // 有槽位 + 可命名槽位全部定名（count>1 不算未命名）
  const done = novelNamesStepView(ALL_NAMED_OLD_BACKEND);
  strictEqual(done.state, 'done');
  strictEqual(done.title, '起名已完成');
  strictEqual(done.legacy, false);
  // 有槽位 + 已跳过 → 绿色对勾
  const skipped = novelNamesStepView({ ...MIXED_OLD_BACKEND, skipped: true, names_skipped: true });
  strictEqual(skipped.state, 'done');
  strictEqual(skipped.title, '已跳过着名');
  // 有槽位 + 仍有未命名 → 进行中样式（active），不显示为完成
  const active = novelNamesStepView(MIXED_OLD_BACKEND);
  strictEqual(active.state, 'active');
  strictEqual(active.title, '还有 1 个槽位待命名');
  // 无槽位旧任务（GET names has_slots=false）→ 保持灰色 skipped，不显示对勾，带 title 提示
  const legacy = novelNamesStepView(RES_LEGACY_NO_SLOTS);
  strictEqual(legacy.state, 'skipped');
  strictEqual(legacy.title, '旧任务未带槽位，跳过起名');
  strictEqual(legacy.legacy, true);
  // 旧任务在 names 数据返回前（hook 未启用，resp=null）也按 skipped
  const legacyNoResp = novelNamesStepView(null, { hasSlots: false });
  strictEqual(legacyNoResp.state, 'skipped');
  strictEqual(legacyNoResp.title, '旧任务未带槽位，跳过起名');
  // 加载中/未就绪 → 中性 pending，不闪错 done/active
  const loading = novelNamesStepView(null, { hasSlots: true, loading: true });
  strictEqual(loading.state, 'pending');
  strictEqual(loading.title, '起名状态读取中…');
  const loadFailed = novelNamesStepView(null, { hasSlots: true, loading: false, error: true });
  strictEqual(loadFailed.state, 'pending');
  strictEqual(loadFailed.title, '起名状态暂不可用');
  // 只剩 count>1 槽位未命名不算未完成
  const onlyUnsupported = novelNamesStepView({ ...ALL_NAMED_OLD_BACKEND, unresolved_slots: ['ITEM1'] });
  strictEqual(onlyUnsupported.state, 'done');
  // 没有可命名槽位（has_slots=true 但全是 count>1）→ done
  strictEqual(novelNamesStepView({ has_slots: true, naming_enabled: true, skipped: false, names_skipped: false, slots: [ITEM_UNSUPPORTED], unresolved_slots: ['ITEM1'], unsupported_slots: ['ITEM1'] }).state, 'done');
  const lib = read(NOVEL_LIB);
  ok(lib.includes("export type NovelNamesStepState = 'done' | 'active' | 'skipped' | 'pending';"));
  ok(lib.includes("if (!resp.has_slots) return { state: 'skipped', title: '旧任务未带槽位，跳过起名', legacy: true };"));
  ok(lib.includes("if (opts.hasSlots === false) {"));
  ok(lib.includes("if (resp.skipped || resp.names_skipped) return { state: 'done', title: '已跳过着名', legacy: false };"));
});

test('W420-2 时间线源码：stepState 由 namesView 驱动、节点带 data-step-state 与 title、进度按真实状态、不闪错', () => {
  const page = read(NOVEL_PAGE);
  ok(page.includes('function stepState(key: string, st: any, namesView?: NovelNamesStepView)'));
  ok(page.includes("if (namesView && namesView.state !== 'pending') {"));
  ok(page.includes("if (namesView.state === 'done') return { state: 'done', title: namesView.title };"));
  ok(page.includes("if (namesView.state === 'active') return { state: 'active', title: namesView.title };"));
  ok(page.includes("return { state: '', title: namesView.title, skipped: true };"));
  // 后端未来 steps.names 兼容兜底；旧任务仍灰色跳过
  ok(page.includes('if (steps.names !== undefined) {'));
  ok(page.includes("if (job.has_name_slots === false) return { state: '', title: '旧任务未带槽位，跳过起名', skipped: true };"));
  ok(page.includes("return { state: '', title: namesView?.title || '起名状态读取中…' };"));
  // 节点渲染 data 属性与 title 便于烟测/无障碍
  ok(page.includes('const view = stepState(f.key, st, namesView);'));
  ok(page.includes("const dataState = state === 'done' ? 'done' : state === 'active' ? 'active' : (view.skipped ? 'skipped' : 'pending');"));
  ok(page.includes('title={view.title} data-flow-step={f.key} data-step-state={dataState}'));
  ok(page.includes('function StepTimeline({ st, namesView }'));
  ok(page.includes('<StepTimeline st={st} namesView={namesView} />'));
  // RunPanel 用 namesView；进度百分比：done/skipped 计 1（旧任务不倒退），active/pending 计 0
  ok(page.includes('function RunPanel({ st, log, namesView }'));
  ok(page.includes("const namesUnit = namesView ? (namesView.state === 'done' || namesView.state === 'skipped' ? 1 : 0) : 0;"));
  ok(page.includes('+ (steps.names !== undefined ? (steps.names ? 1 : 0) : namesUnit)'));
  ok(page.includes('<RunPanel st={st} log={log} namesView={namesView} />'));
  // NovelStudio 构造 namesView（GET names + loading/error），不再用旧 namesDone 推导
  ok(page.includes('const namesView = novelNamesStepView(namesData, {'));
  ok(page.includes('loading: namesState.loading,'));
  ok(page.includes('error: !!namesState.error,'));
  ok(!page.includes('namesDone'));
  ok(!page.includes("!!job.names_skipped || Number(job.names_version || 0) > 0"));
  // gate 不受影响（② 起名仍要求先完成立意）
  ok(page.includes("if (stage === 'names') return steps.concept ? { ok: true } : { ok: false, why: '请先完成「① 立意」' };"));
});

test('W420-3 摘要去重：只保留「未命名 Y」一处，不再有「还有 N 个未命名」chip，其他按钮/count>1 标签不变', () => {
  const tab = read(NAMES_TAB);
  const sumStart = tab.indexOf('data-novel-names-summary');
  const sumEnd = tab.indexOf('</div>', sumStart);
  const sumBlock = tab.slice(sumStart, sumEnd);
  ok(sumBlock.includes('<span>槽位 {slots.length}</span>'));
  ok(sumBlock.includes('<span>· 已命名 {namedCount}</span>'));
  ok(sumBlock.includes("<span data-novel-names-unresolved={unresolved.length > 0 ? '' : undefined}>· 未命名 {unresolved.length}</span>"));
  ok(!sumBlock.includes('还有'), '摘要里不应再有「还有 N 个未命名」重复文案');
  strictEqual((sumBlock.match(/未命名/g) || []).length, 1, '摘要中「未命名」只出现一次');
  ok(!tab.includes('还有 {unresolved.length} 个未命名'));
  // data-novel-names-unresolved 仅在 Y>0 时挂出（Y=0 不渲染）
  ok(sumBlock.includes('data-novel-names-unresolved={unresolved.length > 0 ? \'\' : undefined}'));
  // 「采用推荐名」/阶段按钮逻辑不变
  ok(tab.includes('{unresolved.length > 0 && data.naming_enabled && !skipped && ('));
  ok(tab.includes('const stageLabel = novelStageButtonLabel(data);'));
  ok(tab.includes('const stageAction = novelNamesAction(data);'));
  // count>1 单列标签保留
  ok(tab.includes('data-novel-names-unsupported'));
  ok(tab.includes('不支持多名字槽位（count&gt;1）：{unsupported.length} 个，已跳过'));
});
