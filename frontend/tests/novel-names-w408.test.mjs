/**
 * W408 小说起名阶段 UI + 漫剧 skipped 渲染修正。
 * 纯 node：`node --test tests/novel-names-w408.test.mjs`
 *
 * 后端契约（W405，verify/novel-names/report.md §2.8 / backend/app/api/novel_names_routes.py）：
 * - GET  /api/novel/jobs/{id}/names?candidates=3
 * - GET  /api/novel/jobs/{id}/names/candidates?slot=&batch=&count=
 * - POST /api/novel/jobs/{id}/names/{slot}/select  {name}（两段确认第二次带 confirm:true）
 * - POST /api/novel/jobs/{id}/names/{slot}/lock    {locked}
 * - POST /api/novel/jobs/{id}/names/skip           {skipped}
 * 阶段顺序 concept → names → bible → characters → outline → freeze。
 * 占位符渲染显式开关：names_skipped=true 时只显示 label（不显示台账名），普通态显示实名。
 */
import { deepStrictEqual, ok, strictEqual } from 'node:assert';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

const NOVEL_LIB = new URL('../src/lib/novelNames.ts', import.meta.url);
const NOVEL_HOOK = new URL('../src/lib/useNovelNames.ts', import.meta.url);
const NAMES_TAB = new URL('../src/components/NovelNamesTab.tsx', import.meta.url);
const NAME_TEXT = new URL('../src/components/NovelNameText.tsx', import.meta.url);
const NOVEL_PAGE = new URL('../src/components/NovelPage.tsx', import.meta.url);
const DRAMA_LIB = new URL('../src/lib/dramaNames.ts', import.meta.url);
const DRAMA_TEXT = new URL('../src/components/DramaNameText.tsx', import.meta.url);
const DRAMA_INLINE = new URL('../src/components/DramaInlineContent.tsx', import.meta.url);
const API = new URL('../src/lib/api.ts', import.meta.url);
const read = u => readFileSync(u, 'utf8');

// ---------------- 镜像：lib/novelNames.ts + 共享占位符切分 ----------------
const KIND_SOURCE = 'P|SECT|ORG|PET|BEAST|PLACE|SKILL|ITEM|TITLE|WORK';
const SLOT_NAME_RE = new RegExp(`^(${KIND_SOURCE})([1-9][0-9]?)$`);
const KIND_LABELS = {
  P: '人名', SECT: '宗门/门派', ORG: '组织/公司', PET: '宠物', BEAST: '妖兽/怪兽',
  PLACE: '地名', SKILL: '功法/技能', ITEM: '法宝/道具', TITLE: '称号', WORK: '书名/剧名',
};
const ROLE_LABELS = { protagonist: '主角', protagonist_faction: '主角阵营', core_scene: '核心场景', key_item: '关键道具' };

function normalizeNovelNamesResp(raw) {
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
    novel_job_id: String(r.novel_job_id ?? r.job_id ?? ''),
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
    job_placeholders: Array.isArray(r.job_placeholders) ? r.job_placeholders : [],
  };
}
// W417：count>1（count_supported=false）槽位不算未命名；unsupported 单列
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
function novelNameableSlots(resp) {
  return (resp?.slots || []).filter(s => s.count_supported !== false);
}
function novelActionableUnresolved(resp) {
  return novelNameableSlots(resp).filter(s => !String(s.name ?? '').trim());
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
function novelSlotGenerateDisabled(resp, slot) {
  if (!resp || !slot) return true;
  if (!resp.has_slots) return true;
  if (!resp.naming_enabled) return true;
  if (resp.skipped) return true;
  if (slot.count_supported === false) return true;
  if (slot.locked) return true;
  return false;
}
function novelSlotSelectDisabled(resp, slot) {
  if (!resp || !slot) return true;
  if (!resp.naming_enabled || resp.skipped) return true;
  if (slot.count_supported === false) return true;
  if (slot.locked) return true;
  return false;
}
function novelSlotLockDisabled(slot) {
  if (!slot) return true;
  if (slot.count_supported === false) return true;
  return !String(slot.name ?? '').trim();
}
function novelAdoptTargets(resp) {
  if (!resp || !resp.has_slots || !resp.naming_enabled || resp.skipped) return [];
  const unresolved = new Set(novelUnresolvedSlots(resp));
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
function novelStageButtonLabel(resp) {
  const nameable = (resp?.slots || []).filter(s => s.count_supported !== false);
  const named = nameable.filter(s => String(s.name ?? '').trim()).length;
  const unresolved = nameable.filter(s => !String(s.name ?? '').trim()).length;
  if (named === 0) return '生成推荐名';
  if (resp?.skipped || resp?.names_skipped) return '重新起名';
  if (unresolved > 0) return '补齐推荐名';
  return '重新起名';
}
function novelNamesAction(resp) {
  if (!resp || !resp.has_slots || !resp.naming_enabled) return 'none';
  const nameable = (resp?.slots || []).filter(s => s.count_supported !== false);
  if (!nameable.length) return 'none';
  if (resp.skipped || resp.names_skipped) return 'reroll';
  const named = nameable.filter(s => String(s.name ?? '').trim()).length;
  if (named === 0) return 'fill';
  if (nameable.filter(s => !String(s.name ?? '').trim()).length > 0) return 'fill';
  return 'reroll';
}
const NOVEL_NAME_ERROR_HINT = {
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
function novelNameErrorText(e) {
  const raw = String(e?.message || e || '').replace(/^HTTP \d+:\s*/, '').trim();
  if (raw && raw !== '[object Object]' && !/^HTTP \d+$/.test(raw)) return raw;
  const code = String(e?.body?.detail?.code || e?.body?.code || e?.code || '');
  return NOVEL_NAME_ERROR_HINT[code] || NOVEL_NAME_ERROR_HINT[code.toUpperCase()] || '操作失败，请稍后重试';
}
function novelSelectNeedsConfirm(resp, hadName) {
  if (!hadName) return false;
  if (!resp || typeof resp !== 'object') return false;
  const r = resp;
  if (r.applied === false && r.requires_confirm === true) return true;
  if (r.requires_confirm === true && r.applied === undefined && r.renamed === undefined) return true;
  return false;
}
function novelSelectConfirmedOk(resp) {
  if (!resp || typeof resp !== 'object') return false;
  return resp.applied !== false;
}
function novelRenameConfirmView(resp, slotLabel) {
  const r = resp && typeof resp === 'object' ? resp : {};
  const chapters = [];
  const outlines = [];
  const pushChapter = v => { const n = Number(v); if (Number.isFinite(n) && !chapters.includes(n)) chapters.push(n); };
  const pushOutline = v => { const s = String(v ?? '').trim(); if (s && !outlines.includes(s)) outlines.push(s); };
  for (const x of Array.isArray(r.affected_chapter_idxs) ? r.affected_chapter_idxs : []) pushChapter(x);
  for (const x of Array.isArray(r.affected_outline_paths) ? r.affected_outline_paths : []) pushOutline(x);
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
    ? r.updated_characters.filter(x => x && typeof x === 'object').map(x => ({ id: x.id, name: x.name }))
    : [];
  return {
    slot, oldName, newName,
    title: `${label}：${oldName || '待命名'} → ${newName || '待命名'}`,
    message: `影响 ${chapters.length} 章、${outlines.length} 条大纲；不会自动替换已写正文`,
    chapterIdxs: chapters, outlinePaths: outlines, updatedCharacters,
    requiresConfirm: r.requires_confirm === true || chapters.length > 0 || outlines.length > 0,
  };
}
function novelRenameNotice(resp, slotLabel) {
  const v = novelRenameConfirmView(resp, slotLabel);
  if (v.chapterIdxs.length || v.outlinePaths.length) return `改名已生效：${v.message}`;
  if (v.updatedCharacters.length) return `改名已生效：已同步 ${v.updatedCharacters.length} 个角色名；不会自动替换已写正文`;
  return '';
}
// 共享占位符渲染镜像（lib/dramaNames.ts，W408 显式开关）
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
function dramaNameChunks(text, names, fallbackSlots, opts = {}) {
  const slotMap = new Map((names?.slots || []).map(s => [s.slot, s]));
  const nameMap = {};
  if (opts.useLedgerNames !== false) {
    for (const item of names?.available_names || []) {
      if (item?.slot && item?.name) nameMap[item.slot] = item.name;
    }
    for (const s of names?.slots || []) if (String(s.name ?? '').trim()) nameMap[s.slot] = String(s.name).trim();
  }
  const useLedgerNames = opts.useLedgerNames !== undefined
    ? opts.useLedgerNames
    : !(names?.skipped || names?.names_skipped);
  return splitDramaNameText(text).map(seg => {
    if (seg.type === 'text') return { type: 'text', text: seg.text };
    if (!seg.valid) return { type: 'chip', slot: '', kind: '', resolved: false, invalid: true, label: '待命名', tooltip: '无法识别的占位符' };
    const s = slotMap.get(seg.slot);
    const name = useLedgerNames ? String(s?.name || nameMap[seg.slot] || '').trim() : '';
    if (name) return { type: 'chip', slot: seg.slot, kind: seg.kind, name, resolved: true, label: name, tooltip: `槽位 ${seg.slot} · 已选：${name}` };
    const label = String(s?.label || '').trim() || dramaFallbackSlotLabel(seg.slot, seg.kind, fallbackSlots);
    return { type: 'chip', slot: seg.slot, kind: seg.kind, name: '', resolved: false, label, tooltip: `槽位 ${seg.slot} · ${label} · 尚未命名` };
  });
}

const SLOTS = [
  { slot: 'P1', kind: 'P', label: '待命名·主角（女·古风）', role: 'protagonist', gender: 'female', era: 'ancient', count: 1, count_supported: true, name: null, locked: false, next_batch: 1, candidates: [{ name: '林葳', pinyin: 'lin wei', tags: ['polyphone'] }, { name: '苏晚', pinyin: 'su wan' }] },
  { slot: 'SECT1', kind: 'SECT', label: '待命名·主角阵营（古风）', role: 'protagonist_faction', era: 'ancient', count: 1, count_supported: true, name: '玉京宗', locked: true, next_batch: 1, candidates: [] },
  { slot: 'ITEM1', kind: 'ITEM', label: '待命名·关键道具', role: 'key_item', count: 2, count_supported: false, name: null, locked: false, warning: 'count=2 暂不支持：一个槽位只维护 1 个名字；请拆成多个槽位或改为 count=1', next_batch: 1, candidates: [] },
];
const RES = normalizeNovelNamesResp({
  novel_job_id: 'j1', naming_enabled: true, has_slots: true, skipped: false,
  slots: SLOTS, unresolved_slots: ['P1', 'ITEM1'], unsupported_slots: ['ITEM1'], names_version: 0,
});
const RES_NAMED = normalizeNovelNamesResp({
  ...RES,
  slots: [
    { ...SLOTS[0], name: '沈砚舟', locked: false },
    { ...SLOTS[1], name: '玉京宗', locked: true },
  ],
  unresolved_slots: [],
});

// ---------------- 阶段注册 / 路由展示 ----------------
test('W408-1 小说阶段顺序注册 names（concept → names → bible → …），标签重排为 ①–⑥', () => {
  const page = read(NOVEL_PAGE);
  ok(page.includes("{ key: 'names', label: '② 起名'"));
  ok(page.includes("names: '② 起名', bible: '③ 设定', characters: '④ 角色', outline: '⑤ 大纲', freeze: '⑥ 锁定'"));
  ok(page.includes("{ key: 'names', label: '起名' }, { key: 'bible', label: '设定圣经' }"));
  ok(page.includes("names: 'names', bible: 'bible'"));
  ok(page.includes("names: '起名'"));
  ok(page.includes("if (stage === 'names') return steps.concept ? { ok: true } : { ok: false, why: '请先完成「① 立意」' };"));
  ok(page.includes("if (stage === 'characters') return steps.bible ? { ok: true } : { ok: false, why: '请先完成「③ 设定圣经」' };"));
  ok(page.includes("if (stage === 'outline') return steps.characters ? { ok: true } : { ok: false, why: '请先完成「④ 角色」' };"));
  ok(page.includes("if (stage === 'freeze') return steps.outline ? { ok: true } : { ok: false, why: '请先生成「⑤ 分卷大纲」' };"));
  ok(page.includes("data-stage-button={s.key}"));
  ok(page.includes("if (s.key === 'names') runNamesStage(); else doAct(s.key);"));
  // 阶段运行沿用后端现有 POST /stage/{stage}，不发明接口
  ok(page.includes("api.novelStage(jobId, stage, body)"));
  ok(page.includes("await doAct('names', undefined, label);"));
  // 起名页签
  ok(page.includes("{tab === 'names' && ("));
  ok(page.includes('<NovelNamesTab'));
  // StepTimeline 有 names 步骤
  ok(page.includes("{ key: 'names', label: '起名' }"));
  // W420：起名节点状态改由 GET names 驱动的 stepState 分支；后端 steps.names 作为兼容兜底
  ok(page.includes('function stepState(key: string, st: any, namesView?: NovelNamesStepView)'));
  ok(page.includes('if (steps.names !== undefined) {'));
  ok(page.includes("if (job.has_name_slots === false) return { state: '', title: '旧任务未带槽位，跳过起名', skipped: true };"));
});

test('W408-2 起名阶段按钮文案按真实状态：无定名「生成推荐名」/部分定名「补齐推荐名」/全部定名「重新起名」', () => {
  const RES_NO_NAMES = { ...RES, slots: RES.slots.map(s => ({ ...s, name: null })) };
  const RES_PARTIAL = normalizeNovelNamesResp({
    ...RES,
    slots: [{ ...SLOTS[0], name: '沈砚舟' }, { ...SLOTS[1], name: null }],
    unresolved_slots: ['SECT1'],
  });
  strictEqual(novelStageButtonLabel(RES_NO_NAMES), '生成推荐名');
  strictEqual(novelStageButtonLabel(RES_PARTIAL), '补齐推荐名');
  strictEqual(novelStageButtonLabel(RES_NAMED), '重新起名');
  strictEqual(novelNamesAction(RES_NO_NAMES), 'fill');
  strictEqual(novelNamesAction(RES_PARTIAL), 'fill');
  strictEqual(novelNamesAction(RES_NAMED), 'reroll');
  strictEqual(novelNamesAction({ ...RES_NAMED, skipped: true }), 'reroll');
  const tab = read(NAMES_TAB);
  ok(tab.includes('const stageLabel = novelStageButtonLabel(data);'));
  ok(tab.includes('const stageAction = novelNamesAction(data);'));
  ok(tab.includes('data-run-names-stage'));
  ok(tab.includes("disabled={stageBusy || skipBusy || adoptBusy || stageAction === 'none'}"));
  ok(tab.includes("skipped ? '已跳过着名：重新起名会恢复使用新名字'"));
  const page = read(NOVEL_PAGE);
  ok(page.includes('const namesRunLabel = novelStageButtonLabel(namesState.data);'));
  ok(page.includes('const namesAction = novelNamesAction(namesState.data);'));
  ok(page.includes('会运行起名阶段补齐缺失槽位的推荐名，并影响后续设定/大纲/正文；已写正文不会自动替换。已锁定或手选的槽位不会覆盖。'));
  ok(page.includes('会运行起名阶段为未选槽位生成推荐名，并影响后续设定/大纲/正文；已写正文不会自动替换。'));
  ok(page.includes('confirmText: label,'));
  ok(page.includes("if (namesAction === 'reroll') {"));
  ok(page.includes('void startReroll();'));
  // 阶段按钮旧任务无槽位禁用
  ok(page.includes("const noSlots = s.key === 'names' && st.job?.has_name_slots === false;"));
  ok(page.includes("noSlots ? '旧任务未带起名槽位，沿用原有流程'"));
});

// ---------------- 无槽位 / 跳过 / 关闭开关 ----------------
test('W408-3 旧任务 has_slots=false 只显示说明，无候选/按钮', () => {
  const empty = normalizeNovelNamesResp({ novel_job_id: 'old', has_slots: false, slots: [], naming_enabled: true });
  strictEqual(empty.has_slots, false);
  const tab = read(NAMES_TAB);
  ok(tab.includes('该任务未带起名槽位（旧灵感/旧任务），沿用原有流程'));
  ok(tab.includes('if (!data.has_slots) {'));
  const idx = tab.indexOf('if (!data.has_slots)');
  const block = tab.slice(idx, tab.indexOf('\n  }\n', idx) + 4);
  ok(!block.includes('data-adopt-recommended'));
  ok(!block.includes('data-run-names-stage'));
  ok(!block.includes('data-novel-change-batch'));
  ok(!block.includes('data-skip-names'));
});

test('W408-4 已跳过横幅 + 取消跳过（POST skip skipped=false 后刷新）', () => {
  const skip = normalizeNovelNamesResp({ novel_job_id: 'j1', has_slots: true, names_skipped: true, slots: SLOTS });
  strictEqual(skip.skipped, true);
  strictEqual(skip.names_skipped, true);
  const tab = read(NAMES_TAB);
  ok(tab.includes('已跳过着名：后续设定/大纲/正文由模型自行起名，导出不受占位符限制'));
  ok(tab.includes('onClick={() => { void doSkip(false); }}'));
  ok(tab.includes('await api.novelNameSkip(jobId, skipped);'));
  strictEqual(novelSlotGenerateDisabled(skip, skip.slots[0]), true);
  strictEqual(novelSlotSelectDisabled(skip, skip.slots[0]), true);
  ok(tab.includes('data-novel-names-skipped'));
});

test('W408-5 names_skipped 时渲染一律只用 label（显式开关），不显示台账名', () => {
  const resp = normalizeNovelNamesResp({
    novel_job_id: 'j1', has_slots: true, names_skipped: true,
    slots: [{ ...SLOTS[0], name: '沈砚舟' }, SLOTS[1]],
  });
  // 显式 useLedgerNames=false：即便 slot.name 有台账名，也只显示 label
  const skippedChunks = dramaNameChunks('《{{P1}}》与{{SECT1}}', resp, SLOTS, { useLedgerNames: false });
  const chips = skippedChunks.filter(c => c.type === 'chip');
  strictEqual(chips.length, 2);
  strictEqual(chips[0].resolved, false);
  strictEqual(chips[0].label, '待命名·主角（女·古风）');
  strictEqual(chips[1].label, '待命名·主角阵营（古风）');
  const plainSkipped = skippedChunks.map(c => c.type === 'text' ? c.text : c.label).join('');
  ok(!plainSkipped.includes('沈砚舟') && !plainSkipped.includes('玉京宗'));
  ok(!plainSkipped.includes('{{'));
  // 普通态同一份响应（开关 true）显示实名
  const normalChunks = dramaNameChunks('《{{P1}}》与{{SECT1}}', resp, SLOTS, { useLedgerNames: true });
  deepStrictEqual(normalChunks.filter(c => c.type === 'chip').map(c => c.label), ['沈砚舟', '玉京宗']);
  // 自动判断：skipped 响应不传开关也只用 label（漫剧/小说共用口径）
  const autoSkip = dramaNameChunks('{{P1}}', resp, SLOTS);
  strictEqual(autoSkip.find(c => c.type === 'chip').label, '待命名·主角（女·古风）');
  ok(!autoSkip.map(c => c.text || c.label).join('').includes('沈砚舟'));
  // 渲染器源码显式开关
  const text = read(NAME_TEXT);
  ok(text.includes('useLedgerNames: boolean'));
  ok(text.includes('dramaNameChunks(text, names, fallbackSlots, { useLedgerNames })'));
  ok(text.includes("data-use-ledger-names={useLedgerNames ? 'true' : 'false'}"));
  ok(text.includes("const useLedgerNames = !(data?.skipped || data?.names_skipped);"));
  const page = read(NOVEL_PAGE);
  ok(page.includes('useLedgerNames={!namesSkipped}'));
  ok(page.includes('const namesSkipped = !!(namesData?.skipped || namesData?.names_skipped);'));
});

test('W408-6 漫剧 skipped 渲染修正：DramaNameText/Inline 显式开关只用 label，起名标签仍显示台账行', () => {
  const lib = read(DRAMA_LIB);
  ok(lib.includes('useLedgerNames?: boolean'));
  ok(lib.includes("const useLedgerNames = opts.useLedgerNames ?? !(names?.skipped || names?.names_skipped);"));
  ok(lib.includes("const name = useLedgerNames ? String(s?.name || nameMap[seg.slot] || '').trim() : '';"));
  const text = read(DRAMA_TEXT);
  ok(text.includes('useLedgerNames?: boolean'));
  ok(text.includes('dramaNameChunks(text, names, fallbackSlots, { useLedgerNames })'));
  ok(text.includes('const useLedgerNames = !!data && !(data.skipped || data.names_skipped);'));
  const inline = read(DRAMA_INLINE);
  ok(inline.includes('const namesSkipped = !!(namesState.data?.skipped || namesState.data?.names_skipped);'));
  ok(inline.includes('useLedgerNames={!namesSkipped}'));
  // 漫剧起名标签本身仍显示保留的台账行 + 横幅
  const dramaTab = read(new URL('../src/components/DramaNamesTab.tsx', import.meta.url));
  ok(dramaTab.includes('当前：{currentName}'));
  ok(dramaTab.includes('已跳过着名：后续大纲/剧本由模型自行起名，导出不受占位符限制'));
});

test('W408-7 naming_enabled=false：提示关闭、禁用生成/换批/选名，已有名仍显示', () => {
  const off = normalizeNovelNamesResp({ ...RES, naming_enabled: false, slots: [...RES.slots, { ...SLOTS[1], slot: 'P2', name: '李居素', locked: false }] });
  strictEqual(off.naming_enabled, false);
  strictEqual(novelSlotGenerateDisabled(off, off.slots[0]), true);
  strictEqual(novelSlotSelectDisabled(off, off.slots[0]), true);
  strictEqual(novelSlotLockDisabled(off.slots[1]), false);
  deepStrictEqual(novelAdoptTargets(off), []);
  const tab = read(NAMES_TAB);
  ok(tab.includes('起名生成已关闭'));
  ok(tab.includes('已有台账名字仍会显示并用于导出；生成候选、换批与选名已禁用。'));
  ok(tab.includes('data-novel-current-name'));
});

// ---------------- 采用推荐名 / 锁定 ----------------
test('W408-8 采用推荐名只在点击后逐个 select，挂载不静默写', () => {
  const targets = novelAdoptTargets(RES);
  deepStrictEqual(targets, [{ slot: 'P1', name: '林葳', label: '待命名·主角（女·古风）' }]);
  const tab = read(NAMES_TAB);
  ok(tab.includes('data-adopt-recommended'));
  ok(tab.includes("{adoptBusy ? `正在采用推荐名（${adoptProgress}）…` : '采用推荐名'}"));
  ok(tab.includes('onClick={() => { void adoptRecommended(); }}'));
  const effects = tab.match(/useEffect\([\s\S]*?\}, \[[^\]]*\]\);/g) || [];
  ok(effects.length > 0);
  for (const e of effects) {
    ok(!e.includes('adoptRecommended'));
    ok(!e.includes('novelNameSelect'));
    ok(!e.includes('novelNameLock'));
    ok(!e.includes('novelNameSkip'));
  }
  const lockedEmpty = RES.slots.map(s => ({ ...s, locked: true }));
  deepStrictEqual(novelAdoptTargets({ ...RES, slots: lockedEmpty }), []);
  const unsupported = RES.slots.map(s => ({ ...s, count_supported: false }));
  deepStrictEqual(novelAdoptTargets({ ...RES, slots: unsupported }), []);
  // 首次采用不带 confirm
  ok(tab.includes('const resp = await api.novelNameSelect(jobId, t.slot, t.name);'));
});

test('W408-9 未选名锁定禁用并提示；有名字才能锁/解锁', () => {
  strictEqual(novelSlotLockDisabled(RES.slots[0]), true);
  strictEqual(novelSlotLockDisabled(RES.slots[1]), false);
  const tab = read(NAMES_TAB);
  ok(tab.includes("title={lockDisabled ? '先选定名字再锁定'"));
  ok(tab.includes('disabled={lockDisabled || busy}'));
  ok(tab.includes('await api.novelNameLock(jobId, slot.slot, locked);'));
  ok(tab.includes('已锁定：先解锁再更换名字。'));
});

// ---------------- 两段改名确认（兼容旧版） ----------------
test('W408-10 两段确认判定：新后端 applied=false+requires_confirm 才二次确认；旧版直接生效不弹', () => {
  // 新后端第一段
  strictEqual(novelSelectNeedsConfirm({ applied: false, requires_confirm: true, renamed: true }, true), true);
  strictEqual(novelSelectNeedsConfirm({ applied: false, requires_confirm: true }, true), true);
  // 兼容字段：requires_confirm 但无 renamed/applied
  strictEqual(novelSelectNeedsConfirm({ requires_confirm: true, affected_chapter_idxs: [2] }, true), true);
  // 旧版已直接生效（有 renamed，无 applied=false）
  strictEqual(novelSelectNeedsConfirm({ renamed: true, requires_confirm: true, applied: undefined, affected_chapter_idxs: [2] }, true), false);
  // 新后端已直接生效
  strictEqual(novelSelectNeedsConfirm({ applied: true, renamed: true, requires_confirm: false }, true), false);
  // 首次起名永不确认
  strictEqual(novelSelectNeedsConfirm({ applied: false, requires_confirm: true }, false), false);
  strictEqual(novelSelectNeedsConfirm({ requires_confirm: true }, false), false);
  // 确认后响应生效判定
  strictEqual(novelSelectConfirmedOk({ applied: true, renamed: true }), true);
  strictEqual(novelSelectConfirmedOk({ applied: false }), false);
});

test('W408-11 确认视图列出受影响章/大纲与不自动替换正文；旧版直接生效提示受影响集', () => {
  const resp = {
    slot: 'P1', name: '林葳', old_name: '沈砚舟', renamed: true, names_version: 1,
    requires_confirm: true, affected_chapter_idxs: [2, 5], affected_outline_paths: ['volume[1].summary', 'chapter[2].goal', 'outline.main_line'],
    updated_characters: [{ id: 12, name: '林葳' }],
  };
  const view = novelRenameConfirmView(resp, '待命名·主角（女·古风）');
  strictEqual(view.title, '待命名·主角（女·古风）：沈砚舟 → 林葳');
  strictEqual(view.message, '影响 2 章、3 条大纲；不会自动替换已写正文');
  deepStrictEqual(view.chapterIdxs, [2, 5]);
  deepStrictEqual(view.outlinePaths, ['volume[1].summary', 'chapter[2].goal', 'outline.main_line']);
  ok(view.requiresConfirm);
  strictEqual(novelRenameNotice(resp, '主角'), '改名已生效：影响 2 章、3 条大纲；不会自动替换已写正文');
  // 兼容只在 invalidations 里带受影响信息
  const inv = novelRenameConfirmView({ slot: 'P1', name: 'b', old_name: 'a', invalidations: [{ affected_chapter_idxs: [7], affected_outline_paths: ['chapter[7].title'] }] });
  deepStrictEqual(inv.chapterIdxs, [7]);
  deepStrictEqual(inv.outlinePaths, ['chapter[7].title']);
  // 无受影响项但同步了角色名
  strictEqual(novelRenameNotice({ slot: 'P1', name: 'b', old_name: 'a', updated_characters: [{ id: 1, name: 'b' }] }), '改名已生效：已同步 1 个角色名；不会自动替换已写正文');
  strictEqual(novelRenameNotice({ slot: 'P1', name: 'a', old_name: 'a', renamed: false }), '');
});

test('W408-12 两段请求源码：先 {name} 不带 confirm；确认框点「确定改名」才发 confirm:true；取消不发', () => {
  const tab = read(NAMES_TAB);
  // 第一段
  ok(tab.includes('const resp = await api.novelNameSelect(jobId, slot.slot, name);'));
  ok(tab.includes('if (novelSelectNeedsConfirm(resp, hadName)) {'));
  ok(tab.includes('const hadName = !!String(slot.name ?? \'\').trim();'));
  // 第二段只在对话框确认按钮里
  ok(tab.includes("const resp = await api.novelNameSelect(jobId, rename.slot, rename.name, { confirm: true });"));
  ok(tab.includes("if (!novelSelectConfirmedOk(resp)) {"));
  ok(tab.includes("setError('后端未确认改名生效，请稍后重试');"));
  // 取消不发请求
  ok(tab.includes('onClick={onClose}>取消</button>'));
  ok(tab.includes("onClick={() => { void confirm(); }}>{busy ? '提交中…' : '确定改名'}"));
  // 旧版直接生效路径：不弹确认框，提示受影响集并刷新
  ok(tab.includes('const notice = novelRenameNotice(resp, slot.label);'));
  ok(tab.includes("if (notice) push('success', '改名已生效', notice.replace(/^改名已生效：/, ''));"));
  ok(tab.includes("else push('success', '已选定名字', `${slot.label || slot.slot} → ${name}`);"));
  // 弹窗展示受影响集
  ok(tab.includes('确认改名影响'));
  ok(tab.includes('data-novel-rename-confirm'));
  ok(tab.includes('data-affected-chapters'));
  ok(tab.includes('data-affected-outline'));
  ok(tab.includes('第 ${i} 章'));
  ok(tab.includes('createPortal(content, document.body)'));
  // API 第二个请求带 confirm:true
  const api = read(API);
  ok(api.includes('novelNameSelect: (jobId: string, slot: string, name: string, opts?: { locked?: boolean; confirm?: boolean })'));
  ok(api.includes("if (opts?.confirm === true) body.confirm = true;"));
});

test('W408-13 两段确认后刷新并清理手填；首次起名直接生效', () => {
  const tab = read(NAMES_TAB);
  ok(tab.includes('const onRenameConfirmed = async (slot: string) => {'));
  ok(tab.includes('setHandValue(prev => ({ ...prev, [slot]: \'\' }));'));
  ok(tab.includes('setHandOpen(prev => ({ ...prev, [slot]: false }));'));
  ok(tab.includes('await reload();'));
  ok(tab.includes('onChanged?.();'));
  // 首次起名：hadName=false → helper 不确认
  strictEqual(novelSelectNeedsConfirm({ requires_confirm: true, applied: false }, false), false);
});

// ---------------- 换批 / 错误 / count_supported ----------------
test('W408-14 换一批用 next_batch；候选不足显示可读错误并保留重试/手填', () => {
  const tab = read(NAMES_TAB);
  ok(tab.includes('nextBatch: Number(slot.next_batch ?? 1)'));
  ok(tab.includes('const batch = batchOverride != null ? batchOverride : cur.nextBatch;'));
  ok(tab.includes('await api.novelNameCandidates(jobId, slot.slot, batch, 5);'));
  ok(tab.includes('nextBatch: novelNextBatch(Number(resp.batch ?? batch), resp)'));
  ok(tab.includes('data-novel-candidates-error'));
  ok(tab.includes('重试候选'));
  ok(tab.includes('data-novel-handfill-toggle={slot.slot}'));
  strictEqual(novelNameErrorText({ body: { detail: { code: 'INSUFFICIENT' } } }), '候选不足，请手填或稍后重试');
  strictEqual(novelNameErrorText({ message: 'HTTP 409: 可用候选不足（要 5 个，当前只能凑出 2 个）' }), '可用候选不足（要 5 个，当前只能凑出 2 个）');
  strictEqual(novelNameErrorText({ body: { detail: { code: 'insufficient_candidates' } } }), '候选不足，请手填或稍后重试');
});

test('W408-15 错误码可读中文：NAME_CONFLICT / SLOT_LOCKED / NO_NAME_SLOTS / UNSUPPORTED_SLOT_COUNT / BANKS', () => {
  strictEqual(novelNameErrorText({ body: { detail: { code: 'NAME_CONFLICT' } } }), '本书已有同名角色或同名槽位，请换一个名字');
  strictEqual(novelNameErrorText({ body: { detail: { code: 'name_conflict' } } }), '本书已有同名角色或同名槽位，请换一个名字');
  strictEqual(novelNameErrorText({ body: { detail: { code: 'SLOT_LOCKED' } } }), '槽位已锁定，请先解锁再改名');
  strictEqual(novelNameErrorText({ body: { detail: { code: 'slot_locked' } } }), '槽位已锁定，请先解锁再改名');
  strictEqual(novelNameErrorText({ body: { detail: { code: 'NO_NAME_SLOTS' } } }), '该任务没有起名槽位（旧任务走旧行为）');
  strictEqual(novelNameErrorText({ body: { detail: { code: 'UNSUPPORTED_SLOT_COUNT' } } }), '该槽位 count>1，暂不支持多名字');
  strictEqual(novelNameErrorText({ body: { detail: { code: 'BANKS' } } }), '起名词库暂不可用，请稍后重试');
  strictEqual(novelNameErrorText({ body: { detail: { code: 'NAME_SLOT_NOT_FOUND' } } }), '任务没有该槽位');
  strictEqual(novelNameErrorText({ body: { detail: { code: 'INVALID_NAME' } } }), '名字不合法（不能包含 {{ }} 或控制字符）');
  const tab = read(NAMES_TAB);
  ok(tab.includes('novelNameErrorText(e)'));
  ok(tab.includes('data-novel-slot-error'));
  ok(tab.includes('data-novel-names-error'));
  ok(tab.includes('起名状态读取失败'));
  ok(tab.includes('data-novel-names-disabled'));
});

test('W408-16 count_supported=false 槽位显示 warning 并禁用候选/选名/锁定', () => {
  const item = RES.slots[2];
  strictEqual(item.count_supported, false);
  strictEqual(novelSlotGenerateDisabled(RES, item), true);
  strictEqual(novelSlotSelectDisabled(RES, item), true);
  strictEqual(novelSlotLockDisabled(item), true);
  const tab = read(NAMES_TAB);
  ok(tab.includes('data-novel-count-unsupported'));
  ok(tab.includes("slot.warning || `该槽位 count=${slot.count ?? '?'}，暂不支持多名字`"));
  ok(tab.includes('{!countUnsupported && ('));
  ok(tab.includes('const countUnsupported = slot.count_supported === false;'));
});

// ---------------- 占位符展示 ----------------
test('W408-17 普通态渲染实名；未解析/失败回退语义 label；不出现 {{', () => {
  const chunks = dramaNameChunks('《{{WORK1}}》：{{P1}}被{{SECT1}}逐出，在{{PLACE1}}翻身。', {
    slots: [
      { slot: 'WORK1', label: '待命名·核心作品', name: '逆袭手册' },
      { slot: 'P1', label: '待命名·主角（女·古风）', name: '沈砚舟' },
      { slot: 'SECT1', label: '待命名·主角阵营（古风）', name: '玉京宗' },
      { slot: 'PLACE1', label: '待命名·核心场景（古风）', name: null },
    ],
    available_names: [{ slot: 'WORK1', name: '逆袭手册' }, { slot: 'P1', name: '沈砚舟' }, { slot: 'SECT1', name: '玉京宗' }],
    skipped: false,
  }, null, { useLedgerNames: true });
  const chips = chunks.filter(c => c.type === 'chip');
  deepStrictEqual(chips.map(c => c.label), ['逆袭手册', '沈砚舟', '玉京宗', '待命名·核心场景（古风）']);
  deepStrictEqual(chips.map(c => c.resolved), [true, true, true, false]);
  const plain = chunks.map(c => c.type === 'text' ? c.text : c.label).join('');
  strictEqual(plain, '《逆袭手册》：沈砚舟被玉京宗逐出，在待命名·核心场景（古风）翻身。');
  ok(!plain.includes('{{'));
  // names 未加载/读取失败：回退 label（用槽位快照）
  const fb = dramaNameChunks('{{P1}} 与 {{WORK1}}', null, [{ slot: 'P1', kind: 'P', role: 'protagonist', gender: 'female', era: 'ancient' }], { useLedgerNames: true });
  deepStrictEqual(fb.filter(c => c.type === 'chip').map(c => c.label), ['待命名·主角（女·古风）', '待命名·书名/剧名']);
  // 非法/残留花括号 → 待命名 chip，不留原文
  const bad = dramaNameChunks('前{{unknown}}后 {{P1', null, null, { useLedgerNames: true });
  ok(!bad.map(c => c.text || c.label).join('').includes('{{'));
  ok(bad.some(c => c.invalid === true && c.label === '待命名'));
});

test('W408-18 任务页/列表/立意/角色/大纲展示处接入渲染器，且显式开关跟随 skipped', () => {
  const page = read(NOVEL_PAGE);
  // 页头与列表标题：仅含 {{ 时挂载加载器
  ok(page.includes('dramaTextHasToken(job.title)'));
  ok(page.includes('<NovelJobNameText jobId={jobId} text={job.title} />'));
  ok(page.includes('dramaTextHasToken(j.title)'));
  ok(page.includes('<NovelJobNameText jobId={j.job_id} text={j.title} />'));
  ok(page.includes('data-novel-list-title'));
  // 立意：书名 / 一句话 / 卖点
  ok(page.includes('<NovelNameText text={payload.concept.title} names={namesData} useLedgerNames={!namesSkipped} />'));
  ok(page.includes('<NovelNameText text={payload.concept.premise} names={namesData} useLedgerNames={!namesSkipped} />'));
  ok(page.includes('<NovelNameText text={cleanItem(sp)} names={namesData} useLedgerNames={!namesSkipped} />'));
  // 角色/大纲/设定 JSON：含占位符时默认渲染预览，可切「编辑原文」
  ok(page.includes('data-novel-json-preview'));
  ok(page.includes("<NovelNameText text={value} names={names} useLedgerNames={useLedgerNames} />"));
  ok(page.includes('含占位符的字段按已选名渲染展示；原文保留占位符模板'));
  ok(page.includes('编辑原文'));
  ok(page.includes('返回渲染展示'));
  ok(page.split('names={namesData} useLedgerNames={!namesSkipped}').length - 1 >= 3);
  // 章节标题也走渲染器
  ok(page.includes('第{c.chapter_idx}章 <NovelNameText text={c.title || \'\'} names={namesData} useLedgerNames={!namesSkipped} />'));
  // 共享缓存 hook
  const hook = read(NOVEL_HOOK);
  ok(hook.includes('const cache = new Map<string, NovelNamesEntry>();'));
  ok(hook.includes('const inflight = new Map<string, Promise<NovelNamesEntry>>();'));
  ok(hook.includes('if (!force && cur?.data && cur.candidates >= candidates && !cur.error) return cur;'));
  ok(page.includes('const namesState = useNovelNames(jobId, {'));
  // 列表项标题无占位符时不发请求（由条件挂载保证）
  ok(page.includes("{dramaTextHasToken(j.title)\n                        ? <NovelJobNameText"));
});

test('W408-19 起名标签源码：加载/错误/空态、分组、候选卡片、手填失败不假成功、刷新', () => {
  const tab = read(NAMES_TAB);
  ok(tab.includes('data-novel-names-loading'));
  ok(tab.includes('data-novel-names-error'));
  ok(tab.includes('data-novel-names-no-slots'));
  ok(tab.includes('data-novel-names-tab'));
  ok(tab.includes('data-novel-name-slot={slot.slot}'));
  ok(tab.includes('data-novel-current-name'));
  ok(tab.includes('data-novel-candidate-name={cname}'));
  ok(tab.includes('data-novel-select-candidate={cname}'));
  ok(tab.includes('data-novel-change-batch={slot.slot}'));
  ok(tab.includes('data-novel-handfill-input={slot.slot}'));
  ok(tab.includes('data-novel-lock-toggle={slot.slot}'));
  ok(tab.includes('data-novel-names-unresolved'));
  ok(tab.includes('const submitHand = async (slot: NovelNameSlot) => {'));
  ok(tab.includes("const r = await doSelect(slot, handValue[slot.slot] || '');"));
  ok(tab.includes("if (r === 'ok') {"));
  ok(tab.includes('pinyin'));
  ok(tab.includes('namingCandidateTags(c)'));
  ok(tab.includes('grid-cols-1 sm:grid-cols-2'));
  ok(tab.includes('min-w-0'));
  ok(tab.includes('max-h-[86vh] overflow-y-auto'));
  ok(tab.includes('role="dialog" aria-modal="true" aria-label="确认改名影响"'));
});

test('W408-20 names 阶段进度：未解析/跳过/无槽位视为完成；有名字且无未解析视为完成', () => {
  strictEqual(novelNamesDone(RES), false);
  strictEqual(novelNamesDone({ ...RES, skipped: true }), true);
  strictEqual(novelNamesDone({ ...RES, has_slots: false }), true);
  strictEqual(novelNamesDone(RES_NAMED), true);
  strictEqual(novelNamedCount(RES), 1);
  strictEqual(novelNamedCount(RES_NAMED), 2);
});
