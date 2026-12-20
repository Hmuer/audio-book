/**
 * W427 灵感编辑弹窗占位符保护。
 * 纯 node：`node --test tests/inspiration-edit-placeholders-w427.test.mjs`
 *
 * 覆盖：
 * - findBadPlaceholders / scanPlaceholderField 与后端 placeholders.py 同口径；
 * - 嵌套 payload 文本展开（跳过 name_slots）；
 * - 占位符可读标签（未定名复用 slotPendingLabel、台账已定名优先）；
 * - 删除占位符检测（旧行 null 恒空、仍被别处引用不算删除）；
 * - 弹窗源码接线（新条目才校验、字段级中文错误、二次确认、payload 文本域保留）。
 */
import { deepStrictEqual, ok, strictEqual } from 'node:assert';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

const DETAIL = new URL('../src/components/InspirationDetailPage.tsx', import.meta.url);
const LIB = new URL('../src/lib/placeholder.ts', import.meta.url);
const read = u => readFileSync(u, 'utf8');

// ---------------- 镜像：lib/placeholder.ts 的新增纯函数 ----------------
const KIND_SOURCE = 'P|SECT|ORG|PET|BEAST|PLACE|SKILL|ITEM|TITLE|WORK';
const PLACEHOLDER_SOURCE = `\\{\\{(${KIND_SOURCE})([1-9][0-9]?)\\}\\}`;
const ANY_BRACE_SOURCE = '\\{\\{[^{}\\n]*\\}\\}';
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
const SLOT_NAME_RE = new RegExp(`^(${KIND_SOURCE})([1-9][0-9]?)$`);

function slotKindOf(spec) {
  const k = String(spec?.kind ?? '').trim().toUpperCase();
  if (k in KIND_LABELS) return k;
  const m = SLOT_NAME_RE.exec(String(spec?.slot ?? '').trim());
  return m ? m[1] : '';
}
function slotRoleLabel(spec) {
  const role = String(spec?.role ?? '').trim();
  if (role && ROLE_LABELS[role]) return ROLE_LABELS[role];
  const kind = slotKindOf(spec);
  return (kind && KIND_LABELS[kind]) || String(spec?.slot ?? '').trim() || '未命名';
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
function slotPendingLabel(spec) {
  const bits = [];
  const gender = slotGenderLabel(spec?.gender);
  const era = slotEraLabel(spec?.era);
  if (gender) bits.push(gender);
  if (era) bits.push(era);
  return `待命名·${slotRoleLabel(spec)}${bits.length ? `（${bits.join('·')}）` : ''}`;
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
function findPlaceholderSlots(text) {
  const raw = String(text ?? '');
  const out = [];
  const re = new RegExp(PLACEHOLDER_SOURCE, 'g');
  let m;
  while ((m = re.exec(raw)) !== null) {
    const slot = `${m[1]}${m[2]}`;
    if (!out.includes(slot)) out.push(slot);
  }
  return out;
}
function findBadPlaceholders(text) {
  const raw = String(text ?? '');
  if (!raw) return [];
  const goodSpans = [];
  const goodRe = new RegExp(PLACEHOLDER_SOURCE, 'g');
  let gm;
  while ((gm = goodRe.exec(raw)) !== null) goodSpans.push([gm.index, gm.index + gm[0].length]);
  const bad = [];
  const anyRe = new RegExp(ANY_BRACE_SOURCE, 'g');
  let am;
  while ((am = anyRe.exec(raw)) !== null) {
    const start = am.index;
    const end = start + am[0].length;
    if (goodSpans.some(([s, e]) => s <= start && end <= e)) continue;
    bad.push(am[0]);
  }
  const stripped = raw.replace(new RegExp(ANY_BRACE_SOURCE, 'g'), '');
  if (stripped.includes('{{') || stripped.includes('}}')) bad.push('halves:{{/}}');
  return bad;
}
function scanPlaceholderField(text, opts = {}) {
  const raw = String(text ?? '');
  if (!raw) return [];
  const out = [];
  const add = msg => { if (!out.includes(msg)) out.push(msg); };
  for (const bad of findBadPlaceholders(raw)) {
    if (bad === 'halves:{{/}}') add('花括号不成对：存在多余的 {{ 或 }}，占位符须完整写成 {{KINDn}}（如 {{P1}}）');
    else add(`占位符「${bad}」无法解析：应为 {{KINDn}}（如 {{P1}}、{{SECT1}}），KIND 须为大写、序号 1–99；不需要请直接删除`);
  }
  const tokens = findPlaceholderSlots(raw);
  if (opts.declaredSlots != null) {
    const declared = new Set(Array.from(opts.declaredSlots, s => String(s)));
    for (const slot of tokens) {
      if (!declared.has(slot)) add(`占位符 {{${slot}}} 未在槽位清单中声明，请从文本中删除或恢复原有占位符`);
    }
  }
  if (opts.forbidPlaceholders && tokens.length) {
    add(`工作标题不能包含占位符（${tokens.map(t => `{{${t}}}`).join('、')}），请删除或移到正文`);
  }
  return out;
}
function collectNestedTextValues(value, prefix = '', out = []) {
  if (value == null) return out;
  if (typeof value === 'string') { out.push({ label: prefix, value }); return out; }
  if (Array.isArray(value)) {
    value.forEach((v, i) => collectNestedTextValues(v, `${prefix}[${i}]`, out));
    return out;
  }
  if (typeof value === 'object') {
    for (const [k, v] of Object.entries(value)) {
      if (k === 'name_slots') continue;
      collectNestedTextValues(v, prefix ? `${prefix}.${k}` : k, out);
    }
  }
  return out;
}
function resolvedNamesFromLedger(map) {
  const out = {};
  for (const [slot, entry] of Object.entries(map || {})) {
    const name = String(entry?.name ?? '').trim();
    if (name) out[slot] = name;
  }
  return out;
}
function slotEditLabel(spec, ledgerMap) {
  const slot = String(spec?.slot ?? '').trim();
  const name = slot ? String(resolvedNamesFromLedger(ledgerMap)[slot] ?? '').trim() : '';
  return name ? `已定名：${name}` : slotPendingLabel(spec);
}
function collectPlaceholderGuide(fields, slots, ledgerMap) {
  const map = nameSlotMap(slots);
  const names = resolvedNamesFromLedger(ledgerMap);
  const order = [];
  const fieldsBySlot = new Map();
  for (const f of fields) {
    for (const t of collectNestedTextValues(f.value)) {
      for (const slot of findPlaceholderSlots(t.value)) {
        if (!fieldsBySlot.has(slot)) { fieldsBySlot.set(slot, []); order.push(slot); }
        const label = t.label ? `${f.label}·${t.label}` : f.label;
        const arr = fieldsBySlot.get(slot);
        if (!arr.includes(label)) arr.push(label);
      }
    }
  }
  return order.map(slot => {
    const spec = map.get(slot) || { slot, kind: slot.replace(/[0-9]+$/, '') };
    const name = String(names[slot] ?? '').trim();
    return {
      slot, token: `{{${slot}}}`, spec,
      label: slotEditLabel(spec, ledgerMap),
      resolvedName: name || null,
      fields: fieldsBySlot.get(slot) || [],
    };
  });
}
function asObj(v) {
  if (v && typeof v === 'object' && !Array.isArray(v)) return v;
  if (typeof v === 'string' && v.trim()) {
    try { const p = JSON.parse(v); return p && typeof p === 'object' && !Array.isArray(p) ? p : {}; }
    catch { return {}; }
  }
  return {};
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
function inspirationPlaceholderSlots(item) {
  const it = asObj(item);
  return collectPlaceholderSlots({
    title: it.title, logline: it.logline, theme: it.theme, hook: it.hook, rhythm: it.rhythm,
    platform_advice: it.platform_advice, monetization_advice: it.monetization_advice,
    protagonist_json: asObj(it.protagonist_json ?? it.protagonist),
    novel_payload: asObj(it.novel_payload_json ?? it.novel_payload),
    drama_payload: asObj(it.drama_payload_json ?? it.drama_payload),
  });
}
function removedPlaceholderSlots(originalItem, currentReferenced) {
  const slots = normalizeNameSlots(originalItem?.name_slots);
  if (slots == null) return [];
  const declared = new Set(slots.map(s => s.slot));
  const before = inspirationPlaceholderSlots(originalItem).filter(s => declared.has(s));
  const now = new Set(Array.from(currentReferenced, s => String(s)));
  return before.filter(s => !now.has(s));
}

// ================= 1. 与后端同口径的非法/成对检查 =================
test('W427-1 非法占位符与不成对花括号：与后端 find_bad_placeholders 同口径', () => {
  deepStrictEqual(findBadPlaceholders('普通人名与 {单花括号} 不报'), []);
  deepStrictEqual(findBadPlaceholders('{{P1}} 与 {{SECT12}} 都合法'), []);
  deepStrictEqual(findBadPlaceholders('{{P1}}{{P2}}'), []);
  deepStrictEqual(findBadPlaceholders('{{p1}}'), ['{{p1}}']);
  deepStrictEqual(findBadPlaceholders('{{P0}}、{{P100}}、{{ P1 }}'), ['{{P0}}', '{{P100}}', '{{ P1 }}']);
  deepStrictEqual(findBadPlaceholders('{{P1}'), ['halves:{{/}}']);
  deepStrictEqual(findBadPlaceholders('P1}}'), ['halves:{{/}}']);
  deepStrictEqual(findBadPlaceholders('{{{{P1}}}}'), ['halves:{{/}}']);
  deepStrictEqual(findBadPlaceholders('{{P1}}\n换行后的孤立 {{'), ['halves:{{/}}']);
});

test('W427-2 字段级中文错误：非法体/不成对/未声明/标题禁占位符', () => {
  deepStrictEqual(scanPlaceholderField('{{P1}} 的旅程', { declaredSlots: ['P1'] }), []);
  const invalid = scanPlaceholderField('{{p1}} 的旅程', { declaredSlots: ['P1'] });
  ok(invalid.some(m => m.includes('「{{p1}}」') && m.includes('无法解析')), '非法 token 原样指出');
  ok(invalid.some(m => m.includes('{{KINDn}}') && m.includes('{{P1}}')), '给出合法示例');
  const half = scanPlaceholderField('{{P1}', { declaredSlots: ['P1'] });
  ok(half.some(m => m.includes('花括号不成对')), '孤立 {{ 拦截');
  const undeclared = scanPlaceholderField('{{P9}}', { declaredSlots: ['P1'] });
  ok(undeclared.some(m => m.includes('{{P9}}') && m.includes('未在槽位清单中声明')), '未声明槽位拦截');
  const title = scanPlaceholderField('{{P1}} 传', { declaredSlots: ['P1'], forbidPlaceholders: true });
  ok(title.some(m => m.includes('工作标题不能包含占位符') && m.includes('{{P1}}')), '标题禁占位符');
  strictEqual(scanPlaceholderField('', { declaredSlots: [] }).length, 0);
  // 只有声明校验关闭时（旧条目路径）才不报未声明
  strictEqual(scanPlaceholderField('{{P9}}').length, 0);
});

// ================= 2. 嵌套文本收集 =================
test('W427-3 嵌套 payload 文本展开：跳过 name_slots、带路径', () => {
  const flat = collectNestedTextValues({
    theme: '{{P1}}',
    name_slots: [{ slot: 'P1', note: '{{P9}}' }],
    chapters: [{ title: '{{SECT1}}' }, '{{P1}}'],
    count: 3,
  });
  deepStrictEqual(flat, [
    { label: 'theme', value: '{{P1}}' },
    { label: 'chapters[0].title', value: '{{SECT1}}' },
    { label: 'chapters[1]', value: '{{P1}}' },
  ]);
  deepStrictEqual(collectNestedTextValues(null), []);
});

// ================= 3. 可读标签（token 保留 + 台账优先） =================
test('W427-4 占位符标签：未定名复用 slotPendingLabel、已定名显示实名、保留 token 与出现字段', () => {
  const slots = [
    { slot: 'P1', kind: 'P', role: 'protagonist', gender: 'female', era: 'ancient' },
    { slot: 'WORK1', kind: 'WORK', role: 'core_work' },
  ];
  const ledger = { WORK1: { slot: 'WORK1', name: '长夜将明' } };
  const guide = collectPlaceholderGuide([
    { label: '主题', value: '{{P1}} 与 {{P1}}' },
    { label: '小说 payload', value: { theme: '{{WORK1}}', chapters: ['{{P1}}'], name_slots: ['{{WORK1}}'] } },
  ], slots, ledger);
  strictEqual(guide.length, 2, '按首次出现顺序去重');
  strictEqual(guide[0].slot, 'P1');
  strictEqual(guide[0].token, '{{P1}}', '保留原始 token');
  strictEqual(guide[0].label, '待命名·主角（女·古风）', '未定名复用现有 slotPendingLabel');
  deepStrictEqual(guide[0].fields, ['主题', '小说 payload·chapters[0]']);
  strictEqual(guide[1].token, '{{WORK1}}');
  strictEqual(guide[1].label, '已定名：长夜将明', '台账已定名优先展示实名');
  deepStrictEqual(guide[1].fields, ['小说 payload·theme'], 'name_slots 键不参与显示');
  // 没有槽位定义时也能按 token 类型给出可读标签
  const fallback = collectPlaceholderGuide([{ label: '主题', value: '{{SECT3}}' }], [], {});
  strictEqual(fallback[0].label, '待命名·宗门/门派');
});

// ================= 4. 删除占位符检测 =================
test('W427-5 删除检测：旧条目 null 恒空；仍被别处引用不算删除；按原顺序', () => {
  const item = {
    name_slots: [
      { slot: 'P1', kind: 'P', role: 'protagonist' },
      { slot: 'P2', kind: 'P', role: 'antagonist' },
      { slot: 'P3', kind: 'P', role: 'supporting' },
    ],
    theme: '{{P1}} 与 {{P2}}',
    hook: '{{P1}}',
    novel_payload_json: { notes: '{{P3}}', name_slots: ['{{P1}}'] },
  };
  deepStrictEqual(removedPlaceholderSlots(item, ['P1', 'P2', 'P3']), [], '全部保留不提示');
  deepStrictEqual(removedPlaceholderSlots(item, ['P2', 'P3']), ['P1'], '主题/钩子都删掉 P1');
  deepStrictEqual(removedPlaceholderSlots(item, ['P1']), ['P2', 'P3'], '多个删除按原声明顺序');
  deepStrictEqual(removedPlaceholderSlots({ ...item, name_slots: null }, ['P1']), [], '旧条目(null) 不追溯');
  deepStrictEqual(removedPlaceholderSlots({ ...item, name_slots: [{ slot: 'P1', kind: 'P' }], theme: '纯文字' }, ['P1']), [], '原本未被引用的槽位不算删除');
});

// ================= 5. 弹窗源码接线 =================
test('W427-6 弹窗：name_slots 非 null 才保护；标签面板/字段错误/二次确认/ledgerMap/payload 不变', () => {
  const src = read(DETAIL);
  const lib = read(LIB);
  ok(/collectNestedTextValues, collectPlaceholderGuide,/.test(src), '导入 W427 纯函数');
  ok(/describePlaceholderSlots, inspirationPlaceholderSlots, mergeLedgerEntries,/.test(src));
  ok(/normalizeNameSlots, prefillSafeText, removedPlaceholderSlots, scanPlaceholderField,/.test(src));
  ok(/function EditInspirationDialog\(\{ item, ledgerMap, onClose, push, onSaved \}/.test(src), '弹窗接收 ledgerMap');
  ok(/item=\{d\}\s*\n\s*ledgerMap=\{ledgerMap\}/.test(src), '详情页传入台账 mapping');

  // 标签说明面板：token 原样 + 可读标签 + 出现字段
  ok(/data-edit-placeholder-guide/.test(src), '占位符标签面板');
  ok(/slotsEnabled && slots && slots\.length > 0 && \([\s\S]{0,500}data-edit-placeholder-guide/.test(src), '仅新条目且含槽位时展示');
  ok(/placeholderGuide\.map\(g =>/.test(src) && /data-edit-placeholder=\{g\.slot\}/.test(src));
  ok(/\{g\.token\}/.test(src) && /\{g\.label\}/.test(src), '保留 token 并展示可读标签');
  ok(/出现于：\{g\.fields\.join\('、'\)\}/.test(src), '标出占位符出现字段');
  ok(/当前文本中没有占位符。/.test(src), '空态提示');
  ok(/export function slotPendingLabel/.test(lib) && /return name \? `已定名：\$\{name\}` : slotPendingLabel\(spec\);/.test(lib), '复用 slotPendingLabel');
  ok(/function slotEditLabel[\s\S]{0,260}resolvedNamesFromLedger\(ledgerMap\)/.test(lib));

  // 保存前字段级校验
  ok(/if \(slotsEnabled\) \{\s*\n\s*const errs: Record<string, string> = \{\};/.test(src), '仅新条目(name_slots!==null)进入 W427 校验');
  ok(/scanPlaceholderField\(text, \{ declaredSlots, forbidPlaceholders \}\)/.test(src));
  ok(/scanInto\('title', title, true\)/.test(src), '标题禁占位符');
  for (const key of ['logline', 'theme', 'hook', 'rhythm', 'platform_advice', 'monetization_advice']) {
    ok(new RegExp(`scanInto\\('${key}'`).test(src), `扫描字段 ${key}`);
  }
  ok(/scanInto\(`protagonist\.\$\{k\}`, protag\[k\] \?\? ''\)/.test(src), '主角四字段逐个扫描');
  ok(/scanPayload\('novel_payload', '小说 payload', novelObj\)/.test(src) && /scanPayload\('drama_payload', '漫剧 payload', dramaObj\)/.test(src), 'payload 嵌套字符串也扫描');
  ok(/setFieldErrors\(errs\);/.test(src) && /占位符格式有误，请按字段下方的提示修正后再保存。/.test(src));
  ok(/role="alert" data-field-error=\{field\}/.test(src), '字段下方中文错误');
  for (const field of ['title', 'logline', 'theme', 'hook', 'rhythm', 'platform_advice', 'monetization_advice', 'novel_payload', 'drama_payload']) {
    ok(new RegExp(`<EditFieldError field="${field}"`).test(src), `字段 ${field} 下渲染错误`);
  }
  ok(/aria-invalid=\{fieldErrors\.theme \? true : undefined\}/.test(src), '无障碍 aria-invalid');
  ok(/clearFieldError\('theme'\)/.test(src), '改动字段清对应错误');

  // 删除占位符二次确认
  ok(/removedPlaceholderSlots\(item, inspirationPlaceholderSlots\(currentView\)\)/.test(src), '按提交内容检测被删占位符');
  ok(/const confirmed = !!removalPending && removalPending\.slots\.join\(','\) === removed\.join\(','\);/.test(src), '确认签名与当前删除集合一致才放行');
  ok(/if \(removed\.length && !confirmed\) \{\s*\n\s*setRemovalPending\(\{ slots: removed \}\);\s*\n\s*return;\s*\n\s*\}/.test(src), '第一次保存只提示、return 不调 API');
  const pendingAt = src.indexOf('setRemovalPending({ slots: removed });');
  const patchAt = src.indexOf('await api.inspirationPatch(item.id');
  ok(pendingAt > 0 && patchAt > pendingAt, '确认闸门在 PATCH 之前');
  ok(/setRemovalPending\(prev => \(prev \? null : prev\)\)/.test(src), '字段改动作废旧确认');
  ok(/data-removal-confirm/.test(src) && /role="alert"/.test(src), '内联确认提示区');
  ok(/将移除占位符：\{pendingRemovalItems\.map\(it => `\$\{it\.token\}（\$\{it\.label\}）`\)\.join\('、'\)\}/.test(src), '列出 token + 可读标签');
  ok(/\{removalPending \? '返回修改' : '取消'\}/.test(src), '返回修改不丢编辑');
  ok(/\{busy \? '保存中…' : removalPending \? '确认移除并保存' : '保存'\}/.test(src), '二次点击确认按钮');
  ok(/onClick=\{\(\) => \{ if \(removalPending\) setRemovalPending\(null\); else onClose\(\); \}\}/.test(src), '返回修改清除待确认');
  ok(/slotsEnabled && slots && slots\.length > 0/.test(src));

  // 旧条目 & payload 文本域 & W400 约定不回退
  ok(/const \[title, setTitle\] = useState\(String\(item\.title \|\| ''\)\);/.test(src), 'W400：标题仍按原始文本回显');
  ok(/小说 payload（JSON，一键创建小说时使用）/.test(src) && /漫剧 payload（JSON，一键创建漫剧时使用）/.test(src), 'payload JSON 文本域保持原样');
  ok(/novel_payload_json: novelObj, drama_payload_json: dramaObj,/.test(src), '提交 payload 键名不变');
  ok(!/name_slots_json/.test(src), '不触碰 name_slots_json 语义/不发送 name_slots');
  ok(!/slotsEnabled && .*<EditFieldError/.test(src), '旧条目不渲染占位符字段错误');
});
