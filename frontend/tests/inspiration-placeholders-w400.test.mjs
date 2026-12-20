/**
 * W400 灵感占位符：详情 chip / 选名弹层 / 台账 / 复制 / 创建预填。
 * 纯 node：`node --test tests/inspiration-placeholders-w400.test.mjs`
 *
 * 后端契约（W398/W393 真实代码）：
 * - 详情 GET /api/inspirations/{id} 追加 name_slots（数组 | 旧行 null）与 name_warnings（字符串数组）；
 * - 占位符 {{KINDn}}，10 类，n 1..99；
 * - 台账 GET /api/naming/ledger?owner_type=inspiration&owner_id=<id> → {items:[{slot,name,locked,superseded,...}]}
 * - 台账 PUT /api/naming/ledger/{owner_type}/{owner_id} body 必须带 slot/kind/action（write/lock/unlock/clear），
 *   返回 {entry,created,changed}；
 * - generate tone 是单个字符串（不是数组），count 8–10。
 */
import { deepStrictEqual, ok, strictEqual } from 'node:assert';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

const DETAIL = new URL('../src/components/InspirationDetailPage.tsx', import.meta.url);
const RICH = new URL('../src/components/InspirationRichText.tsx', import.meta.url);
const POP = new URL('../src/components/NameSlotPopover.tsx', import.meta.url);
const DRAMA = new URL('../src/components/CreateDramaDialog.tsx', import.meta.url);
const LIST = new URL('../src/components/InspirationPage.tsx', import.meta.url);
const APP = new URL('../src/app/page.tsx', import.meta.url);
const LIB = new URL('../src/lib/placeholder.ts', import.meta.url);
const API = new URL('../src/lib/api.ts', import.meta.url);
const read = u => readFileSync(u, 'utf8');

// ---------------- 镜像：lib/placeholder.ts ----------------
const KIND_SOURCE = 'P|SECT|ORG|PET|BEAST|PLACE|SKILL|ITEM|TITLE|WORK';
const PLACEHOLDER_SOURCE = `\\{\\{(${KIND_SOURCE})([1-9][0-9]?)\\}\\}`;
const SLOT_NAME_RE = new RegExp(`^(${KIND_SOURCE})([1-9][0-9]?)$`);
const ROLE_LABELS = {
  protagonist: '主角', antagonist: '反派', supporting: '配角', functional: '功能角色',
  protagonist_faction: '主角阵营', antagonist_faction: '反派阵营', neutral_faction: '中立势力',
  protagonist_org: '主角组织', antagonist_org: '反派组织', neutral_org: '中立组织',
  companion: '伙伴宠物', mascot: '萌宠', antagonist_pet: '敌方灵宠',
  ally: '友方妖兽', enemy: '敌对妖兽', mount: '坐骑', monster: '凶兽',
  core_scene: '核心场景', recurring_scene: '常驻场景', backdrop: '背景地点',
  protagonist_skill: '主角功法', antagonist_skill: '反派功法', support_skill: '辅助功法',
  key_item: '关键道具', clue_item: '线索道具', macguffin: '核心宝物',
  protagonist_title: '主角称号', antagonist_title: '反派称号', honorific: '尊称',
  core_work: '核心作品', referenced_work: '引用作品',
};
const KIND_LABELS = {
  P: '人名', SECT: '宗门/门派', ORG: '组织/公司', PET: '宠物', BEAST: '妖兽/怪兽',
  PLACE: '地名', SKILL: '功法/技能', ITEM: '法宝/道具', TITLE: '称号', WORK: '书名/剧名',
};
const SLOT_GENDER_TO_FILTER = { male: '男', female: '女', unknown: '中性' };
const SLOT_ERA_TO_FILTER = { modern: '现代', ancient: '古风', xianxia: '古风' };
const SLOT_PENDING_PREFIX = '待命名';
const NAMING_SLOT_CANDIDATE_COUNT = 8;

function slotKindOf(spec) {
  const k = String(spec?.kind ?? '').trim().toUpperCase();
  if (k in KIND_LABELS) return k;
  const slot = String(spec?.slot ?? '').trim();
  const m = SLOT_NAME_RE.exec(slot);
  return m ? m[1] : '';
}
function normalizeNameSlots(raw) {
  if (raw == null) return null;
  let val = raw;
  if (typeof raw === 'string') {
    const t = raw.trim();
    if (!t) return null;
    try { val = JSON.parse(t); } catch { return null; }
  }
  if (!Array.isArray(val)) return null;
  const out = [];
  for (const x of val) {
    if (!x || typeof x !== 'object' || Array.isArray(x)) continue;
    const slot = typeof x.slot === 'string' ? x.slot.trim() : '';
    if (!slot) continue;
    out.push({ ...x, slot });
  }
  return out;
}
function nameSlotMap(slots) {
  const map = new Map();
  for (const s of Array.isArray(slots) ? slots : []) {
    if (s && typeof s.slot === 'string' && s.slot) map.set(s.slot, s);
  }
  return map;
}
function slotToneList(spec) {
  const tone = spec?.tone;
  const arr = Array.isArray(tone) ? tone : (typeof tone === 'string' ? [tone] : []);
  const out = [];
  for (const t of arr) {
    const s = String(t ?? '').trim();
    if (s && !out.includes(s)) out.push(s);
  }
  return out;
}
function slotGenderLabel(v) {
  const s = String(v ?? '').trim();
  if (!s) return '';
  const low = s.toLowerCase();
  if (low === 'male') return '男';
  if (low === 'female') return '女';
  if (low === 'unknown') return '中性';
  return s;
}
function slotEraLabel(v) {
  const s = String(v ?? '').trim();
  if (!s) return '';
  const low = s.toLowerCase();
  if (low === 'modern') return '现代';
  if (low === 'ancient' || low === 'xianxia') return '古风';
  return s;
}
function slotRoleLabel(spec) {
  const role = String(spec?.role ?? '').trim();
  if (role && ROLE_LABELS[role]) return ROLE_LABELS[role];
  const kind = slotKindOf(spec);
  if (kind && KIND_LABELS[kind]) return KIND_LABELS[kind];
  return String(spec?.slot ?? '').trim() || '未命名';
}
function slotChipLabel(spec) {
  const parts = [slotRoleLabel(spec)];
  const gender = slotGenderLabel(spec?.gender);
  const era = slotEraLabel(spec?.era);
  if (gender) parts.push(gender);
  if (era) parts.push(era);
  return parts.join('·');
}
function slotPendingLabel(spec) {
  const role = slotRoleLabel(spec);
  const bits = [];
  const gender = slotGenderLabel(spec?.gender);
  const era = slotEraLabel(spec?.era);
  if (gender) bits.push(gender);
  if (era) bits.push(era);
  return `${SLOT_PENDING_PREFIX}·${role}${bits.length ? `（${bits.join('·')}）` : ''}`;
}
function slotRequirementText(spec) {
  const slot = String(spec?.slot ?? '').trim() || '?';
  const kind = slotKindOf(spec);
  const parts = [`槽位 ${slot}`];
  if (kind) parts.push(`类型 ${KIND_LABELS[kind] || kind}`);
  const role = String(spec?.role ?? '').trim();
  if (role) parts.push(`角色 ${ROLE_LABELS[role] || role}`);
  const gender = slotGenderLabel(spec?.gender);
  if (gender) parts.push(`性别 ${gender}`);
  const era = slotEraLabel(spec?.era);
  if (era) parts.push(`年代 ${era}`);
  const tones = slotToneList(spec);
  if (tones.length) parts.push(`气质 ${tones.join('、')}`);
  const count = Number(spec?.count);
  if (Number.isFinite(count) && count > 0) parts.push(`数量 ${count}`);
  return parts.join(' · ');
}
function splitPlaceholderText(text, slots) {
  const raw = String(text ?? '');
  if (!raw) return [];
  const map = nameSlotMap(slots);
  const out = [];
  const re = new RegExp(PLACEHOLDER_SOURCE, 'g');
  let last = 0;
  let m;
  while ((m = re.exec(raw)) !== null) {
    if (m.index > last) out.push({ type: 'text', text: raw.slice(last, m.index) });
    const kind = m[1];
    const slot = `${m[1]}${m[2]}`;
    out.push({ type: 'slot', raw: m[0], slot, kind, spec: map.get(slot) || null });
    last = m.index + m[0].length;
  }
  if (last < raw.length) out.push({ type: 'text', text: raw.slice(last) });
  return out;
}
function findPlaceholderSlots(text) {
  const raw = String(text ?? '');
  if (!raw) return [];
  const out = [];
  const re = new RegExp(PLACEHOLDER_SOURCE, 'g');
  let m;
  while ((m = re.exec(raw)) !== null) {
    const slot = `${m[1]}${m[2]}`;
    if (!out.includes(slot)) out.push(slot);
  }
  return out;
}
function collectPlaceholderSlots(value, out = []) {
  if (value == null) return out;
  if (typeof value === 'string') {
    for (const s of findPlaceholderSlots(value)) if (!out.includes(s)) out.push(s);
    return out;
  }
  if (Array.isArray(value)) {
    for (const v of value) collectPlaceholderSlots(v, out);
    return out;
  }
  if (typeof value === 'object') {
    for (const [k, v] of Object.entries(value)) {
      if (k === 'name_slots') continue;
      collectPlaceholderSlots(v, out);
    }
  }
  return out;
}
function mergeLedgerEntries(items) {
  const out = {};
  if (!Array.isArray(items)) return out;
  for (const x of items) {
    if (!x || typeof x !== 'object') continue;
    if (typeof x.slot !== 'string' || !x.slot.trim()) continue;
    if (x.superseded === true) continue;
    out[x.slot.trim()] = { ...x, slot: x.slot.trim() };
  }
  return out;
}
function upsertLedgerEntry(map, entry) {
  if (!entry || typeof entry !== 'object') return map;
  const slot = typeof entry.slot === 'string' ? entry.slot.trim() : '';
  if (!slot) return map;
  const next = { ...map };
  if (entry.superseded === true) delete next[slot];
  else next[slot] = { ...entry, slot };
  return next;
}
function resolvedNamesFromLedger(map) {
  const out = {};
  for (const [slot, entry] of Object.entries(map || {})) {
    const name = String(entry?.name ?? '').trim();
    if (name) out[slot] = name;
  }
  return out;
}
function resolvePlaceholderText(text, names) {
  return String(text ?? '').replace(new RegExp(PLACEHOLDER_SOURCE, 'g'), (raw, kind, num) => {
    const slot = `${kind}${num}`;
    const name = String(names?.[slot] ?? '').trim();
    return name || raw;
  });
}
function prefillSafeText(text, slots, ledgerMap) {
  const raw = String(text ?? '');
  if (!raw) return '';
  if (slots == null) return raw;
  const map = nameSlotMap(slots);
  const names = resolvedNamesFromLedger(ledgerMap);
  return raw.replace(new RegExp(PLACEHOLDER_SOURCE, 'g'), (tok, kind, num) => {
    const slot = `${kind}${num}`;
    const name = String(names[slot] ?? '').trim();
    if (name) return name;
    const spec = map.get(slot) || { slot, kind };
    return slotPendingLabel(spec);
  });
}
function pickSlotTone(spec, toneVocab) {
  const tones = slotToneList(spec);
  if (!tones.length) return '';
  const vocab = Array.isArray(toneVocab) ? toneVocab.map(x => String(x).trim()).filter(Boolean) : [];
  if (vocab.length) return tones.find(t => vocab.includes(t)) || '';
  return tones[0];
}
function slotToGenerateBody(spec, opts = {}) {
  const kind = slotKindOf(spec);
  const requested = Number(opts.count);
  const count = Number.isFinite(requested) ? Math.min(10, Math.max(8, Math.trunc(requested))) : NAMING_SLOT_CANDIDATE_COUNT;
  const body = { kind, count };
  const gender = SLOT_GENDER_TO_FILTER[String(spec?.gender ?? '').trim()];
  if (gender) body.gender = gender;
  const era = SLOT_ERA_TO_FILTER[String(spec?.era ?? '').trim()];
  if (era) body.era = era;
  const tone = pickSlotTone(spec, opts.toneVocab);
  if (tone) body.tone = tone;
  const exclude = [];
  for (const x of Array.isArray(opts.exclude) ? opts.exclude : []) {
    const s = String(x ?? '').trim();
    if (s && !exclude.includes(s)) exclude.push(s);
  }
  if (exclude.length) body.exclude = exclude;
  if (typeof opts.seed === 'number' && Number.isFinite(opts.seed)) body.seed = opts.seed;
  else if (typeof opts.seed === 'string' && opts.seed.trim()) body.seed = opts.seed.trim();
  return body;
}
function slotWriteBody(spec, name, opts = {}) {
  const body = {
    action: 'write',
    slot: String(spec?.slot ?? '').trim(),
    kind: slotKindOf(spec),
    name: String(name ?? '').trim(),
    source: opts.source || 'manual',
    tone: Array.isArray(opts.tone) ? opts.tone.map(x => String(x)) : [],
    tags: Array.isArray(opts.tags) ? opts.tags.map(x => String(x)) : [],
  };
  if (typeof opts.seed === 'number' && Number.isFinite(opts.seed)) body.seed = Math.trunc(opts.seed);
  if (opts.naming_version) body.naming_version = String(opts.naming_version);
  return body;
}
function slotLockBody(spec, locked) {
  return {
    action: locked ? 'lock' : 'unlock',
    slot: String(spec?.slot ?? '').trim(),
    kind: slotKindOf(spec),
  };
}
function asObj(v) {
  if (v == null) return {};
  if (typeof v === 'object' && !Array.isArray(v)) return v;
  if (typeof v === 'string') {
    const t = v.trim();
    if (!t) return {};
    try {
      const p = JSON.parse(t);
      return p && typeof p === 'object' && !Array.isArray(p) ? p : {};
    } catch { return {}; }
  }
  return {};
}
function textOfValue(v) {
  if (v == null) return '';
  if (typeof v === 'string') return v;
  if (typeof v === 'number' || typeof v === 'boolean') return String(v);
  try { return JSON.stringify(v, null, 2); } catch { return String(v); }
}
const PROTAGONIST_LABELS = { identity: '身份', desire: '欲望', obstacle: '阻碍', golden_finger: '金手指' };
function buildInspirationCopySections(item) {
  const it = asObj(item);
  const protagonist = asObj(it.protagonist_json ?? it.protagonist);
  const novel = asObj(it.novel_payload_json ?? it.novel_payload);
  const drama = asObj(it.drama_payload_json ?? it.drama_payload);
  const sections = [];
  const add = (label, value) => {
    const text = textOfValue(value).trim();
    if (text) sections.push({ label, text });
  };
  add('工作标题', it.title);
  add('一句话卖点', it.logline);
  add('主题', it.theme);
  add('核心钩子', it.hook);
  const pLines = [];
  for (const [k, v] of Object.entries(protagonist)) {
    const text = textOfValue(v).trim();
    if (text) pLines.push(`${PROTAGONIST_LABELS[k] || k}：${text}`);
  }
  if (pLines.length) sections.push({ label: '主角设定', text: pLines.join('\n') });
  add('节奏', it.rhythm);
  add('平台建议', it.platform_advice);
  add('变现建议', it.monetization_advice);
  const novelKnown = ['audience', 'genre', 'subgenre', 'theme', 'notes', 'target_chapters', 'words_per_chapter'];
  add('主题正文', novel.theme);
  add('补充意见', novel.notes);
  for (const [k, v] of Object.entries(novel)) {
    if (novelKnown.includes(k) || k === 'source_ids' || v == null || v === '') continue;
    add(k, v);
  }
  const dramaKnown = ['style', 'episodes_target', 'duration_target_sec', 'aspect_ratio', 'visual_refs'];
  add('视觉参考', drama.visual_refs);
  for (const [k, v] of Object.entries(drama)) {
    if (dramaKnown.includes(k) || k === 'source_ids' || v == null || v === '') continue;
    add(k, v);
  }
  return sections;
}
function buildInspirationCopyText(item, mode, ledgerMap) {
  const names = resolvedNamesFromLedger(ledgerMap);
  return buildInspirationCopySections(item).map(s => {
    const text = mode === 'resolved' ? resolvePlaceholderText(s.text, names) : s.text;
    return `${s.label}：\n${text}`;
  }).join('\n\n');
}
function inspirationPlaceholderSlots(item) {
  const it = asObj(item);
  return collectPlaceholderSlots({
    title: it.title, logline: it.logline, theme: it.theme, hook: it.hook,
    rhythm: it.rhythm, platform_advice: it.platform_advice, monetization_advice: it.monetization_advice,
    protagonist_json: asObj(it.protagonist_json ?? it.protagonist),
    novel_payload: asObj(it.novel_payload_json ?? it.novel_payload),
    drama_payload: asObj(it.drama_payload_json ?? it.drama_payload),
  });
}
function unresolvedSlotsInItem(item, ledgerMap) {
  const names = resolvedNamesFromLedger(ledgerMap);
  return inspirationPlaceholderSlots(item).filter(slot => !names[slot]);
}

// ---------------- 真实形状夹具 ----------------
const SLOTS = [
  { slot: 'P1', kind: 'P', role: 'protagonist', gender: 'female', era: 'ancient', tone: ['清冷'], count: 1 },
  { slot: 'SECT1', kind: 'SECT', role: 'antagonist_faction', gender: null, era: 'ancient', tone: ['邪道'], count: 1 },
  { slot: 'ITEM1', kind: 'ITEM', role: 'key_item', gender: null, era: null, tone: ['攻'], count: 1 },
];
const LEDGER_ITEMS = [
  { slot: 'P1', kind: 'P', name: '沈清禾', locked: false, superseded: false, source: 'manual', pinyin: null },
  { slot: 'SECT1', kind: 'SECT', name: null, locked: false, superseded: false },
];
const DETAIL_ITEM = {
  title: '被退婚后我靠鉴宝翻身',
  logline: '{{P1}}被{{SECT1}}逐出家门后，凭{{ITEM1}}逆风翻盘。',
  theme: '逆袭与打脸',
  hook: '{{P1}}当众鉴出{{ITEM1}}的真伪。',
  protagonist_json: { identity: '{{P1}}', desire: '拿回母亲遗物', obstacle: '{{SECT1}}', golden_finger: '{{ITEM1}}' },
  novel_payload_json: { theme: '{{P1}}在{{SECT1}}的压迫下觉醒。', notes: '注意{{P1}}的口吻' },
  drama_payload_json: { visual_refs: '{{SECT1}}山门与{{PLACE1}}' },
  name_slots: SLOTS,
  name_warnings: ['疑似未占位专名「沈清禾」（字段：novel_payload.theme）'],
};

// ================= 1. 占位符解析 / 旧条目兼容 =================
test('W400-1：name_slots 三态（数组/旧行 null/空数组）与占位符切分', () => {
  strictEqual(normalizeNameSlots(null), null, '旧行 null → null');
  strictEqual(normalizeNameSlots(undefined), null);
  deepStrictEqual(normalizeNameSlots([]), [], '新条目无专名 [] 保留（启用渲染器但无 chip）');
  deepStrictEqual(normalizeNameSlots('[{"slot":"P1","kind":"P","role":"protagonist"}]').map(s => s.slot), ['P1'], 'JSON 字符串可解析');
  strictEqual(normalizeNameSlots('not json'), null, '坏 JSON 不崩');
  strictEqual(normalizeNameSlots('{}'), null, '对象不是数组 → null');
  deepStrictEqual(normalizeNameSlots([null, 1, {}, { slot: ' ' }, { slot: ' P1 ', kind: 'P' }]), [{ slot: 'P1', kind: 'P' }], '清洗脏项');

  const segs = splitPlaceholderText('前{{P1}}中{{SECT1}}后', SLOTS);
  deepStrictEqual(segs.map(s => s.type), ['text', 'slot', 'text', 'slot', 'text']);
  strictEqual(segs[1].slot, 'P1');
  strictEqual(segs[1].raw, '{{P1}}');
  strictEqual(segs[1].spec.role, 'protagonist');
  strictEqual(segs[3].slot, 'SECT1');
  strictEqual(segs[3].spec.role, 'antagonist_faction');
  // 未声明 slot：仍是 slot 片段（spec=null，渲染层用 {slot,kind} 兜底），不丢
  const undeclared = splitPlaceholderText('{{PLACE1}}', SLOTS);
  strictEqual(undeclared[0].type, 'slot');
  strictEqual(undeclared[0].slot, 'PLACE1');
  strictEqual(undeclared[0].spec, null);
  // 非法写法保持普通文本（后端 L0 本应拦掉，前端不误渲染）
  deepStrictEqual(splitPlaceholderText('{{p1}}{{P0}}{{P100}}{{ P1 }}', SLOTS).map(s => s.type), ['text']);
  deepStrictEqual(splitPlaceholderText('', SLOTS), []);
  deepStrictEqual(findPlaceholderSlots('{{P1}} {{P1}} {{SECT1}}'), ['P1', 'SECT1'], '按出现顺序去重');
});

// ================= 2. 语义标签 / tooltip =================
test('W400-2：未解析 chip 语义标签（ROLE_LABELS 同口径）与 tooltip；未知/旧值不崩', () => {
  strictEqual(slotChipLabel(SLOTS[0]), '主角·女·古风');
  strictEqual(slotChipLabel(SLOTS[1]), '反派阵营·古风');
  strictEqual(slotChipLabel(SLOTS[2]), '关键道具');
  strictEqual(slotPendingLabel(SLOTS[0]), '待命名·主角（女·古风）');
  strictEqual(slotPendingLabel(SLOTS[2]), '待命名·关键道具');
  // 男性 / 现代 / xianxia / 中文旧值 / 未知值
  strictEqual(slotChipLabel({ slot: 'P2', kind: 'P', role: 'supporting', gender: 'male', era: 'modern' }), '配角·男·现代');
  strictEqual(slotChipLabel({ slot: 'P3', kind: 'P', role: 'antagonist', gender: 'unknown', era: 'xianxia' }), '反派·中性·古风');
  strictEqual(slotChipLabel({ slot: 'P4', kind: 'P', role: 'protagonist', gender: '女', era: '古风' }), '主角·女·古风', '中文旧值原样');
  strictEqual(slotChipLabel({ slot: 'P5', kind: 'P', role: 'legacy_role', gender: 'x', era: '未知年代' }), '人名·x·未知年代', '未知 role 回退 kind 中文，未知 gender/era 原样，不崩');
  strictEqual(slotChipLabel({ slot: 'P6' }), '人名', '缺 role/kind 时从 slot 前缀推 kind');
  strictEqual(slotChipLabel({ slot: 'ZZZ', kind: 'UNKNOWN' }), 'ZZZ', '全缺回退 slot');
  strictEqual(slotRoleLabel(SLOTS[0]), '主角');
  strictEqual(slotRequirementText(SLOTS[0]), '槽位 P1 · 类型 人名 · 角色 主角 · 性别 女 · 年代 古风 · 气质 清冷 · 数量 1');
  ok(slotRequirementText(SLOTS[1]).includes('槽位 SECT1') && slotRequirementText(SLOTS[1]).includes('角色 反派阵营') && slotRequirementText(SLOTS[1]).includes('气质 邪道'));
  strictEqual(slotGenderLabel('male'), '男');
  strictEqual(slotGenderLabel('female'), '女');
  strictEqual(slotGenderLabel('unknown'), '中性');
  strictEqual(slotGenderLabel(''), '');
  strictEqual(slotGenderLabel(null), '');
  strictEqual(slotEraLabel('modern'), '现代');
  strictEqual(slotEraLabel('ancient'), '古风');
  strictEqual(slotEraLabel('xianxia'), '古风');
  strictEqual(slotEraLabel('民国'), '民国');
  // 源码：全部 31 个 ROLE_LABELS 与 W398 一致（抽查 + 数量）
  const libSrc = read(LIB);
  strictEqual((libSrc.match(/protagonist: '主角'|antagonist_faction: '反派阵营'|referenced_work: '引用作品'/g) || []).length, 3);
  const roleKeys = Object.keys(ROLE_LABELS);
  strictEqual(roleKeys.length, 31, '31 个 role 映射');
  for (const k of roleKeys) ok(libSrc.includes(`${k}: '${ROLE_LABELS[k]}'`), `lib 与 W398 ROLE_LABELS 同口径：${k}`);
});

// ================= 3. 台账合并 =================
test('W400-3：台账 items 合并（忽略 superseded/脏项、同 slot 后者优先）与 PUT entry 更新', () => {
  deepStrictEqual(Object.keys(mergeLedgerEntries(null)), []);
  deepStrictEqual(Object.keys(mergeLedgerEntries({})), []);
  const m = mergeLedgerEntries([
    { slot: 'P1', name: '旧名', locked: false },
    { slot: 'P1', name: '新名', locked: true },
    { slot: 'SECT1', name: '青云宗' },
    { slot: 'SECT1', name: '旧宗', superseded: true },
    { slot: '  ', name: '空' },
    null, 3,
  ]);
  deepStrictEqual(Object.keys(m).sort(), ['P1', 'SECT1']);
  strictEqual(m.P1.name, '新名', '同 slot 后者优先');
  strictEqual(m.P1.locked, true);
  strictEqual(m.SECT1.name, '青云宗', 'superseded 不覆盖');
  deepStrictEqual(resolvedNamesFromLedger(m), { P1: '新名', SECT1: '青云宗' });
  strictEqual(Object.keys(resolvedNamesFromLedger({ P1: { slot: 'P1', name: '  ' }, S2: { slot: 'S2', name: null } })).length, 0, '空 name 不算已解析');

  const before = { P1: { slot: 'P1', name: '旧名' } };
  const after = upsertLedgerEntry(before, { slot: 'P1', name: '新名', locked: false });
  strictEqual(before.P1.name, '旧名', '不修改入参');
  strictEqual(after.P1.name, '新名');
  strictEqual(upsertLedgerEntry(after, { slot: 'P1', superseded: true }).P1, undefined, 'superseded 响应会移除');
  strictEqual(upsertLedgerEntry(after, { name: '无 slot' }), after, '无 slot 不更新');
  strictEqual(upsertLedgerEntry(after, null), after);
  // 详情页真实调用链：GET items → merge；PUT entry → upsert；换名/解锁不发假成功
  const detailSrc = read(DETAIL);
  ok(/api\.namingLedger\('inspiration', id\)/.test(detailSrc), '详情页 GET /api/naming/ledger?owner_type=inspiration&owner_id=id');
  ok(/setLedgerMap\(mergeLedgerEntries\(resp\?\.items\)\)/.test(detailSrc), '台账响应 items → merge');
  ok(/setLedgerMap\(prev => upsertLedgerEntry\(prev, entry\)\)/.test(detailSrc), 'PUT 成功 entry → upsert');
  ok(/setLedgerMap\(\{\}\);\s*\n\s*setLedgerError\(errMsg\(e\) \|\| '台账读取失败'\)/.test(detailSrc), 'GET 失败回退为空（全部未解析）+ 可读错误');
});

// ================= 4. 渲染 / 预填 / 未命名计数 =================
test('W400-4：已解析→实名、未解析→语义标签；复制保留占位符；预填绝不留 {{', () => {
  const ledger = mergeLedgerEntries(LEDGER_ITEMS);
  const names = resolvedNamesFromLedger(ledger);
  strictEqual(names.P1, '沈清禾');
  strictEqual(names.SECT1, undefined);

  strictEqual(resolvePlaceholderText('{{P1}}与{{SECT1}}', names), '沈清禾与{{SECT1}}', '复制为成稿：未解析保留原占位符');
  strictEqual(resolvePlaceholderText('{{P1}}', {}), '{{P1}}');
  strictEqual(resolvePlaceholderText('纯文本', names), '纯文本');

  const pre = prefillSafeText('{{P1}}被{{SECT1}}逐出，凭{{ITEM1}}翻盘', SLOTS, ledger);
  strictEqual(pre, '沈清禾被待命名·反派阵营（古风）逐出，凭待命名·关键道具翻盘');
  ok(!pre.includes('{{') && !pre.includes('}}'), '预填绝不出现双花括号');
  strictEqual(prefillSafeText('{{P1}}', null, ledger), '{{P1}}', '旧条目 null 原样不改写');
  strictEqual(prefillSafeText('旧文本{{P1}}', null, ledger), '旧文本{{P1}}', '旧条目不解析');
  strictEqual(prefillSafeText('{{P1}}', [], {}), '待命名·人名', '新条目 [] 遇未声明占位符也改成语义标签');
  strictEqual(prefillSafeText('', SLOTS, ledger), '');
  // 未知 role/gender/era 不崩且不残留括号
  const odd = prefillSafeText('{{P9}}', [{ slot: 'P9', kind: 'P', role: 'legacy', gender: 'x', era: '旧' }], {});
  ok(!odd.includes('{{') && odd.includes('人名') && odd.includes('x') && odd.includes('旧'));
  // 英文旧值映射
  strictEqual(
    prefillSafeText('{{P1}}', [{ slot: 'P1', kind: 'P', role: 'protagonist', gender: 'male', era: 'ancient' }], {}),
    '待命名·主角（男·古风）',
  );

  // 未命名计数：按 item 内所有展示文本去重统计
  deepStrictEqual(inspirationPlaceholderSlots(DETAIL_ITEM), ['P1', 'SECT1', 'ITEM1', 'PLACE1'], '递归到嵌套 payload');
  deepStrictEqual(unresolvedSlotsInItem(DETAIL_ITEM, ledger), ['SECT1', 'ITEM1', 'PLACE1']);
  deepStrictEqual(unresolvedSlotsInItem(DETAIL_ITEM, {}), ['P1', 'SECT1', 'ITEM1', 'PLACE1']);
  deepStrictEqual(unresolvedSlotsInItem({ title: '无占位符', logline: '普通文本' }, {}), []);
  // 字符串 JSON payload 兼容
  deepStrictEqual(inspirationPlaceholderSlots({ novel_payload_json: '{"theme":"{{P1}}的故事"}' }), ['P1']);
});

// ================= 5. 复制内容 =================
test('W400-5：复制为成稿（已解析实名/未解析保留）/ 复制为占位符（原样）', () => {
  const ledger = mergeLedgerEntries(LEDGER_ITEMS);
  const raw = buildInspirationCopyText(DETAIL_ITEM, 'raw', ledger);
  ok(raw.includes('{{P1}}') && raw.includes('{{SECT1}}') && raw.includes('{{ITEM1}}'), '复制为占位符保留原始占位符');
  ok(!raw.includes('沈清禾'), '复制为占位符不使用 ledger 实名');
  ok(raw.includes('工作标题：') && raw.includes('一句话卖点：') && raw.includes('主角设定：') && raw.includes('主题正文：') && raw.includes('视觉参考：'), '按展示区块拼文本');
  ok(raw.includes('被退婚后我靠鉴宝翻身'), '工作标题原样');
  ok(raw.includes('{{PLACE1}}'), '未在 slots 声明的占位符也原样保留，不丢');

  const resolved = buildInspirationCopyText(DETAIL_ITEM, 'resolved', ledger);
  ok(resolved.includes('沈清禾'), '已解析→实名');
  ok(!resolved.includes('{{P1}}'), '已解析占位符被替换');
  ok(resolved.includes('{{SECT1}}') && resolved.includes('{{ITEM1}}'), '未解析保留原占位符');
  ok(resolved.includes('身份：沈清禾'), '主角设定内渲染');
  ok(resolved.includes('注意沈清禾的口吻'), '补充意见内渲染');

  // 全部解析 → 输出无占位符
  const all = mergeLedgerEntries([
    { slot: 'P1', name: '沈清禾' }, { slot: 'SECT1', name: '青云宗' },
    { slot: 'ITEM1', name: '照妖镜' }, { slot: 'PLACE1', name: '临安城' },
  ]);
  const finalText = buildInspirationCopyText(DETAIL_ITEM, 'resolved', all);
  ok(!finalText.includes('{{') && !finalText.includes('}}'), '全部解析后成稿无占位符');
  ok(finalText.includes('青云宗') && finalText.includes('照妖镜') && finalText.includes('临安城'));
  strictEqual(resolvePlaceholderText('{{P1}}', { P1: '沈清禾' }), '沈清禾');
  // 空项不输出
  ok(!buildInspirationCopyText({ title: '只有标题' }, 'resolved', {}).includes('一句话卖点：'));
});

// ================= 6. 槽位生成参数（POST /api/naming/generate） =================
test('W400-6：槽位规格→generate body（中文值、tone 单个字符串、count 8–10、exclude/seed）', () => {
  strictEqual(NAMING_SLOT_CANDIDATE_COUNT, 8);
  deepStrictEqual(slotToGenerateBody(SLOTS[0]), { kind: 'P', count: 8, gender: '女', era: '古风', tone: '清冷' });
  deepStrictEqual(slotToGenerateBody(SLOTS[1]), { kind: 'SECT', count: 8, era: '古风', tone: '邪道' });
  deepStrictEqual(slotToGenerateBody(SLOTS[2]), { kind: 'ITEM', count: 8, tone: '攻' }, '无 gender/era 不传');
  deepStrictEqual(slotToGenerateBody({ slot: 'P1', kind: 'P', gender: 'unknown', era: 'modern' }), { kind: 'P', count: 8, gender: '中性', era: '现代' });
  deepStrictEqual(slotToGenerateBody({ slot: 'P1', kind: 'P', gender: 'male', era: 'xianxia' }), { kind: 'P', count: 8, gender: '男', era: '古风' });
  // count 固定 8–10
  strictEqual(slotToGenerateBody(SLOTS[0], { count: 1 }).count, 8);
  strictEqual(slotToGenerateBody(SLOTS[0], { count: 20 }).count, 10);
  strictEqual(slotToGenerateBody(SLOTS[0], { count: 9 }).count, 9);
  strictEqual(slotToGenerateBody(SLOTS[0], { count: 'abc' }).count, 8);
  // tone：API 只收单个字符串；规格里多个时取词表内第一个
  const multi = { slot: 'P1', kind: 'P', tone: ['隐忍', '清冷', '温润'] };
  strictEqual(slotToGenerateBody(multi, { toneVocab: ['清冷', '温润'] }).tone, '清冷', '挑词表内第一个');
  strictEqual(pickSlotTone(multi, ['清冷', '温润']), '清冷');
  strictEqual(pickSlotTone(multi, []), '隐忍', '无词表取第一个');
  strictEqual(pickSlotTone(multi, ['锋利']), '', '一个都不匹配 → 不传 tone（避免 400）');
  strictEqual(slotToGenerateBody(multi, { toneVocab: ['锋利'] }).tone, undefined);
  strictEqual(pickSlotTone({ slot: 'ITEM1', kind: 'ITEM', tone: '攻' }, ['攻', '守']), '攻', 'tone 字符串也兼容');
  strictEqual(pickSlotTone({ slot: 'ITEM1', kind: 'ITEM' }, []), '');
  // exclude 去重/去空；seed 按 schema（number|string）
  deepStrictEqual(slotToGenerateBody(SLOTS[0], { exclude: ['沈清禾', '沈清禾', ' ', '青云宗'] }).exclude, ['沈清禾', '青云宗']);
  strictEqual(slotToGenerateBody(SLOTS[0], { exclude: [] }).exclude, undefined);
  strictEqual(slotToGenerateBody(SLOTS[0], { seed: 42 }).seed, 42);
  strictEqual(slotToGenerateBody(SLOTS[0], { seed: 'abc' }).seed, 'abc');
  strictEqual(slotToGenerateBody(SLOTS[0], { seed: '' }).seed, undefined);
  // 源码：弹层调用槽位生成工具，count 走常量，不直接拼英文枚举
  const popSrc = read(POP);
  ok(/slotToGenerateBody\(spec, \{[\s\S]{0,160}count: NAMING_SLOT_CANDIDATE_COUNT/.test(popSrc), '弹层按槽位规格调用 generate');
  ok(/api\.namingGenerate\(body as unknown as NamingGenerateReq\)/.test(popSrc));
  ok(!/tone: \[/.test(popSrc), '不在弹层里直接把 tone 数组发给 generate');
});

// ================= 7. 台账写入 / 锁定 =================
test('W400-7：PUT ledger body（write/lock/unlock 都带 slot/kind/action）+ 失败不写假成功', () => {
  deepStrictEqual(slotWriteBody(SLOTS[0], ' 沈清禾 ', {
    source: 'manual', tone: ['清冷'], tags: ['古风'], seed: 42, naming_version: 'v1',
  }), {
    action: 'write', slot: 'P1', kind: 'P', name: '沈清禾', source: 'manual',
    tone: ['清冷'], tags: ['古风'], seed: 42, naming_version: 'v1',
  });
  deepStrictEqual(slotWriteBody(SLOTS[2], '照妖镜'), {
    action: 'write', slot: 'ITEM1', kind: 'ITEM', name: '照妖镜', source: 'manual', tone: [], tags: [],
  });
  strictEqual(slotWriteBody(SLOTS[0], 'x', { seed: null }).seed, undefined);
  strictEqual(slotWriteBody(SLOTS[0], 'x', { seed: '42' }).seed, undefined, '台账 seed 只收 int（字符串不发送）');
  strictEqual(slotWriteBody(SLOTS[0], 'x', { seed: 42.9 }).seed, 42, 'int 取整');
  deepStrictEqual(slotLockBody(SLOTS[0], true), { action: 'lock', slot: 'P1', kind: 'P' });
  deepStrictEqual(slotLockBody(SLOTS[0], false), { action: 'unlock', slot: 'P1', kind: 'P' });
  // 源码：PUT 走 /api/naming/ledger/inspiration/<id>；响应必须带 entry 才更新/提示成功
  const popSrc = read(POP);
  ok(/api\.namingLedgerPut\('inspiration', ownerId, body\)/.test(popSrc), '选名/手填写台账');
  ok(/api\.namingLedgerPut\('inspiration', ownerId, slotLockBody\(spec, nextLocked\)\)/.test(popSrc), '锁定/解锁 action');
  ok(/const saved = resp\?\.entry;[\s\S]{0,260}throw new Error\('台账响应缺少 entry，未能确认保存结果'\)/.test(popSrc), '无 entry 不当成功');
  ok(/onEntry\(saved as NameLedgerEntry\);[\s\S]{0,120}push\('success'/.test(popSrc), '成功后才更新 chip 并提示');
  ok(/setActionError\(errMsg\(e\)\)/.test(popSrc), '失败显示后端可读错误');
  ok(/data-slot-error/.test(popSrc), '错误可见');
  ok(/setActionError\('请输入名字'\)/.test(popSrc), '空手填不提交');
  ok(/setActionError\('当前名字已锁定，先解锁再更换'\)/.test(popSrc), '锁定时手填拦截');
  ok(/disabled=\{locked \|\| !!actionBusy \|\| candLoading\}/.test(popSrc), '锁定时选定按钮禁用');
  ok(/if \(typed === 'lock'|slotLockBody/.test(popSrc));
});

// ================= 8. 详情页集成 / 警告 / 台账错误 / 复制按钮 =================
test('W400-8：详情页仅在 name_slots!==null 时渲染 chip/警告；台账错误回退 + 重试；复制按钮', () => {
  const src = read(DETAIL);
  ok(/normalizeNameSlots\(d\?\.name_slots\)/.test(src), '解析 name_slots');
  ok(/const slotsEnabled = nameSlots !== null;/.test(src), '旧条目 null 不启用');
  ok(/if \(!d\?\.id \|\| !slotsEnabled\)/.test(src), '旧条目不读台账');
  ok(/enabled: slotsEnabled,\s*\n\s*slots: nameSlots,/.test(src), '渲染器传 enabled/slots');
  ok(/<InspirationRichText text=\{d\.title \|\| '\(未命名\)'\} ctx=\{richCtx\} \/>/.test(src), '详情标题也过渲染器');
  ok(/<Row label="一句话卖点"><InspirationRichText text=\{d\.logline\} ctx=\{richCtx\} \/><\/Row>/.test(src), '卖点文本渲染 chip');
  ok(/<InspirationRichText text=\{novelPayload\.theme\} ctx=\{richCtx\} \/>/.test(src), '主题正文渲染 chip');
  ok(/<ExtraRows obj=\{novelPayload\}[\s\S]{0,200}ctx=\{richCtx\}/.test(src), 'payload 附加字段也渲染 chip');
  ok(/<ExtraRows obj=\{dramaPayload\}[\s\S]{0,200}ctx=\{richCtx\}/.test(src));
  ok(/slotsEnabled && nameWarnings\.length > 0/.test(src), '旧条目不显示警告');
  ok(/\{nameWarnings\.length\} 处疑似未占位专名，建议人工检查/.test(src), '软告警文案');
  ok(/title=\{nameWarnings\.join\('\\n'\)\}/.test(src), '告警明细放 tooltip，不阻断');
  ok(/slotsEnabled && ledgerError/.test(src), '台账错误提示');
  ok(/已选名字读取失败，暂按未命名显示：\{ledgerError\}/.test(src), '可读错误 + 按未解析回退');
  ok(/data-ledger-retry/.test(src) && /setLedgerReload\(n => n \+ 1\)/.test(src), '可重试');
  ok(/data-name-warning/.test(src) && /data-ledger-error/.test(src) && /data-ledger-loading/.test(src));
  // 复制按钮（桌面 + 移动菜单）+ 未命名提示
  ok(/data-copy-final/.test(src) && /data-copy-placeholder/.test(src), '两个复制按钮');
  ok(/data-mobile-copy-final/.test(src) && /data-mobile-copy-placeholder/.test(src), '移动菜单也保留两个复制');
  ok(/const copyHint = unresolvedSlots\.length \? `还有 \$\{unresolvedSlots\.length\} 个未命名` : '';/.test(src), '按钮旁未命名提示');
  ok(/\{copyHint && \([\s\S]{0,160}data-copy-unresolved-hint>\{copyHint\}/.test(src));
  ok(/还有 \$\{n\} 个未命名，占位符已原样保留/.test(src), '复制为成稿 toast 提示');
  ok(/buildInspirationCopyText\(d, mode, ledgerMap\)/.test(src), '复制走同一组装函数');
  ok(/copyToClipboard\(text\)/.test(src));
  ok(/const richCtx: PlaceholderRenderContext = \{[\s\S]{0,260}onOpenSlot: \(spec, anchor, narrow\) => setSlotPopover\(\{ spec, anchor, narrow \}\)/.test(src), 'chip 点击打开弹层');
  ok(/<NameSlotPopover[\s\S]{0,400}ownerId=\{id\}/.test(src), '弹层挂详情页');
  ok(/onEntry=\{\(entry: NameLedgerEntry\) => \{[\s\S]{0,200}setLedgerError\(''\)/.test(src), '保存成功后清台账错误');
});

// ================= 9. chip 渲染组件 / 弹层 portal / 窄屏 =================
test('W400-9：chip 组件（实名/虚线/语义/tooltip）与弹层 portal+窄屏抽屉', () => {
  const rich = read(RICH);
  ok(/if \(!ctx\.enabled \|\| ctx\.slots == null\) return <>\{raw\}<\/>;/.test(rich), '旧条目原样文本');
  ok(/const label = resolved \? name : slotChipLabel\(spec\);/.test(rich), '已解析实名 / 未解析语义标签');
  ok(/data-name-chip/.test(rich) && /data-slot=\{seg\.slot\}/.test(rich) && /data-resolved=\{resolved \? 'true' : 'false'\}/.test(rich));
  ok(/slotRequirementText\(spec\)/.test(rich), 'tooltip 含槽位与要求');
  ok(/已选：\$\{name\} · \$\{slotRequirementText\(spec\)\} · 点击更换/.test(rich), '已解析 tooltip');
  ok(/\$\{slotChipLabel\(spec\)\} · \$\{slotRequirementText\(spec\)\} · 点击起名/.test(rich), '未解析 tooltip');
  ok(/1px dashed rgb\(var\(--ink-400\)\)/.test(rich), '未解析虚线 chip');
  ok(/background: 'rgb\(var\(--brand-600\)\)'/.test(rich), '已解析实名 chip 实底');
  ok(/ctx\.onOpenSlot\(spec, anchor, narrow\)/.test(rich) && /getBoundingClientRect\(\)/.test(rich));

  const pop = read(POP);
  ok(/createPortal\(content, document\.body\)/.test(pop), '弹层必须 portal 到 body');
  ok(/data-name-popover/.test(pop));
  ok(/fixed inset-x-0 bottom-0 z-\[86\] max-h-\[82vh\] overflow-y-auto overscroll-contain/.test(pop), '窄屏底部抽屉、限高内部滚动');
  ok(/const isNarrow = narrow \|\| !anchor \|\| vw < 640;/.test(pop));
  ok(/position: 'fixed', left, top: Math\.min\(anchor\.bottom \+ 8/.test(pop), '桌面锚定 chip');
  ok(/data-slot-candidate=\{c\.name\}/.test(pop) && /data-slot-choose=\{c\.name\}/.test(pop), '候选卡与「选定」');
  ok(/c\.pinyin/.test(pop) && /namingCandidateTags\(c\)/.test(pop), '候选展示名字/拼音/标签');
  ok(/data-slot-shuffle/.test(pop), '换一批');
  ok(/data-slot-manual-input/.test(pop) && /data-slot-manual-submit/.test(pop), '手填新名');
  ok(/data-slot-lock/.test(pop), '锁定/解锁');
  ok(/role="dialog"[\s\S]{0,120}aria-modal="true"/.test(pop), '无障碍 dialog');
  ok(/e\.key === 'Escape'/.test(pop), 'Esc 关闭');
  ok(/onClick=\{onClose\}/.test(pop), '遮罩点击关闭');
});

// ================= 10. 创建预填（小说/漫剧） =================
test('W400-10：创建预填走同一渲染器，绝不把 {{...}} 放进输入框', () => {
  const detailSrc = read(DETAIL);
  ok(/const prefillTheme = prefillSafeText\(novelPayload\.theme \|\| d\.theme \|\| '', nameSlots, ledgerMap\);/.test(detailSrc));
  ok(/const prefillNotes = prefillSafeText\(novelPayload\.notes \|\| '', nameSlots, ledgerMap\);/.test(detailSrc));
  ok(/theme: prefillTheme,\s*\n\s*notes: prefillNotes,/.test(detailSrc), '补全后创建小说预填用安全文本');

  const drama = read(DRAMA);
  ok(/import \{ mergeLedgerEntries, normalizeNameSlots, prefillSafeText, type LedgerMap \} from '@\/lib\/placeholder'/.test(drama));
  ok(/const slots = normalizeNameSlots\(d\.name_slots\);/.test(drama), '漫剧预填按条目槽位判定（旧条目 null 不读台账）');
  ok(/if \(slots\) \{[\s\S]{0,260}api\.namingLedger\('inspiration', id\)/.test(drama), '仅新条目读台账');
  ok(/const safe = \(v: unknown\) => prefillSafeText\(v, slots, ledger\);/.test(drama));
  ok(/setTitle\(String\(safe\(d\.title\) \|\| ''\)\);/.test(drama));
  ok(/setLogline\(String\(safe\(d\.logline\) \|\| ''\)\);/.test(drama));
  ok(/setTheme\(String\(safe\(d\.theme\) \|\| ''\)\);/.test(drama));
  ok(/setStyle\(String\(safe\(dp\.style\)\)\);/.test(drama));
  ok(/ledgerFailed = true;/.test(drama) && /名字台账读取失败，未命名处已显示语义标签/.test(drama), '台账失败回退并提示');
  // 预填逻辑源函数：任何未解析占位符都会变成语义标签，不留双花括号
  const pre = prefillSafeText('《{{WORK1}}》与{{P1}}', [
    { slot: 'WORK1', kind: 'WORK', role: 'core_work' },
    { slot: 'P1', kind: 'P', role: 'protagonist', gender: 'female', era: 'ancient' },
  ], mergeLedgerEntries([{ slot: 'WORK1', name: '长夜将明' }]));
  strictEqual(pre, '《长夜将明》与待命名·主角（女·古风）');
  ok(!pre.includes('{{') && !pre.includes('}}'));
});

// ================= 11. 列表/面包屑/浏览器标题不渲染占位符 =================
test('W400-11：列表、面包屑、浏览器标题继续用工作标题（不引入占位符渲染器）', () => {
  const listSrc = read(LIST);
  ok(!/InspirationRichText|@\/lib\/placeholder|name_slots|data-name-chip/.test(listSrc), '灵感列表页不渲染占位符 chip');
  const appSrc = read(APP);
  ok(!/InspirationRichText|@\/lib\/placeholder|name_slots|data-name-chip/.test(appSrc), '路由/面包屑不渲染占位符');
  ok(/R\.name === 'inspiration-detail' && '灵感 · 灵感详情'/.test(appSrc), '面包屑仍是静态「灵感 · 灵感详情」');
  ok(!/document\.title/.test(appSrc), '浏览器标题不写占位符内容');
  // 详情页的编辑弹窗仍以原始文本回显（W427 只追加占位符提示/校验/二次确认，不改回显来源）
  const detailSrc = read(DETAIL);
  ok(/const \[title, setTitle\] = useState\(String\(item\.title \|\| ''\)\);/.test(detailSrc));
});

// ================= 12. API 方法 =================
test('W400-12：api.ts 增加 ledger GET/PUT（路径按真实后端）', () => {
  const apiSrc = read(API);
  ok(/namingLedger: \(ownerType: string, ownerId: string \| number\) =>/.test(apiSrc));
  ok(/\/api\/naming\/ledger\?owner_type=\$\{encodeURIComponent\(ownerType\)\}&owner_id=\$\{encodeURIComponent\(String\(ownerId\)\)\}/.test(apiSrc), 'GET 查询参数');
  ok(/namingLedgerPut: \(ownerType: string, ownerId: string \| number, body: Record<string, unknown>\) =>/.test(apiSrc));
  ok(/\/api\/naming\/ledger\/\$\{encodeURIComponent\(ownerType\)\}\/\$\{encodeURIComponent\(String\(ownerId\)\)\}/.test(apiSrc), 'PUT 路径');
  ok(/\{ method: 'PUT', body: JSON\.stringify\(body\) \}/.test(apiSrc), 'PUT 方法');
  ok(/import type \{ NamingLedgerPutResp, NamingLedgerResp \} from '\.\/placeholder'/.test(apiSrc));
});
