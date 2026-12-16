/**
 * W254 灵感原创风险展示与重复折叠 纯逻辑回归。
 * 纯 node：`node --test tests/drama-originality.test.mjs`
 * 逻辑与 frontend/src/lib/drama.ts 同源（内联镜像）。
 */
import { deepStrictEqual, ok, strictEqual } from 'node:assert';
import { test } from 'node:test';

const ORIGINALITY_META = {
  blocked: { label: '原创风险', tone: 'bad' },
  review: { label: '需人工确认', tone: 'warn' },
  unknown: { label: '未完成检查', tone: 'muted' },
  unchecked: { label: '未检查', tone: 'muted' },
  passed: { label: '通过', tone: 'ok' },
};
function originalityMeta(status) {
  const key = String(status ?? '').trim();
  const hit = ORIGINALITY_META[key];
  if (hit) return { ...hit, known: true };
  return { label: key ? `${key}（unknown）` : '未知', tone: 'muted', known: false };
}
function canCreateFromOriginality(status) {
  const key = String(status ?? '').trim();
  return key !== 'blocked' && key !== 'unknown';
}
function needsOriginalityConfirm(status) { return String(status ?? '').trim() === 'review'; }
const ORIGINALITY_BLOCK_TIP = '项目已因原创风险阻止创建';
function reviewConfirmText() { return '该条目需人工确认原创风险，仍要创建？'; }

function parseOriginalityError(body) {
  if (!body || typeof body !== 'object') return { blocked: false, code: '', reason: '', status: '', riskLevel: '' };
  const nested = (body.detail && typeof body.detail === 'object') ? body.detail : null;
  const payload = nested || body;
  const code = String(payload.code || body.code || '');
  const isOriginality = code.startsWith('ITEM_ORIGINALITY')
    || code === 'ORIGINALITY_UNKNOWN' || code === 'ITEM_DUPLICATE';
  return {
    blocked: isOriginality,
    code,
    reason: String((typeof body.detail === 'string' ? body.detail : '') || payload.detail || ''),
    status: String(payload.originality_status || ''),
    riskLevel: String(payload.risk_level || ''),
  };
}
function duplicateLabel(item) {
  const id = (item || {}).duplicate_of_id;
  return id == null || id === '' ? '' : `与 #${id} 重复`;
}
function splitDuplicates(items) {
  const arr = Array.isArray(items) ? items : [];
  return {
    canonical: arr.filter(i => i?.duplicate_of_id == null || i?.duplicate_of_id === ''),
    duplicates: arr.filter(i => i?.duplicate_of_id != null && i?.duplicate_of_id !== ''),
  };
}
const ORIGINALITY_ELEMENT_LABEL = {
  costume: '服化', setting: '场景', prop: '关键道具', identity: '身份',
  desire: '欲望', conflict: '冲突', world_rule: '世界规则', combo: '独特组合',
};
const COMPLEX_TEXT = '（结构复杂，无法展开）';
function isPlain(v) { return v == null || ['string', 'number', 'boolean'].includes(typeof v); }
function oneLevelText(v) {
  if (isPlain(v)) return String(v ?? '');
  if (Array.isArray(v)) {
    if (v.every(isPlain)) return v.map(x => String(x ?? '')).join('、');
    return COMPLEX_TEXT;
  }
  if (typeof v === 'object') {
    const entries = Object.entries(v);
    if (entries.every(([, val]) => isPlain(val))) {
      return entries.map(([k, val]) => `${ORIGINALITY_ELEMENT_LABEL[k] || k}：${String(val ?? '')}`).join('；');
    }
    return COMPLEX_TEXT;
  }
  return COMPLEX_TEXT;
}
function formatElements(elements) {
  const obj = (elements && typeof elements === 'object' && !Array.isArray(elements)) ? elements : {};
  return Object.entries(obj).map(([k, v]) => ({ label: ORIGINALITY_ELEMENT_LABEL[k] || k, value: oneLevelText(v) }));
}
function formatQueries(queries) {
  const arr = Array.isArray(queries) ? queries : (queries == null ? [] : [queries]);
  return arr.map(q => oneLevelText(q)).filter(t => t !== '');
}
function createGate(status) {
  const key = String(status ?? '').trim();
  if (key === 'passed') return { disabled: false, tip: '' };
  if (key === 'unchecked') return { disabled: false, tip: '首次创建时会自动做原创检查，未通过将被拦截' };
  if (key === 'blocked') return { disabled: true, tip: '项目已因原创风险阻止创建' };
  if (key === 'unknown') return { disabled: true, tip: '原创检查未能完成，请先重跑检查' };
  if (key === 'review') return { disabled: true, tip: '需人工确认原创风险，确认入口待后端上线' };
  return { disabled: true, tip: '项目已因原创风险阻止创建' };
}
function originalityChipClass() { return 'chip !py-0.5 !px-1.5 text-[10.5px] whitespace-nowrap shrink-0'; }

function parseOriginalityDetail(raw) {
  const o = (raw && typeof raw === 'object') ? raw : null;
  const elements = (o?.elements && typeof o.elements === 'object') ? o.elements : {};
  const queries = Array.isArray(o?.queries) ? o.queries : [];
  const hits = Array.isArray(o?.hits) ? o.hits : [];
  const score = o?.score;
  return {
    present: !!o,
    status: String(o?.status || ''), riskLevel: String(o?.risk_level || ''),
    score: score == null ? '' : String(score),
    model: String(o?.model || ''), promptVersion: String(o?.prompt_version || ''),
    checkedAt: String(o?.checked_at || ''), error: String(o?.error || ''),
    elements, queries, hits,
    hasEvidence: hits.length > 0 || queries.length > 0 || Object.keys(elements).length > 0,
  };
}

// ---------- 1. 五种徽标映射 ----------
test('徽标映射：五种状态各有文案与语气', () => {
  deepStrictEqual(originalityMeta('blocked'), { label: '原创风险', tone: 'bad', known: true });
  deepStrictEqual(originalityMeta('review'), { label: '需人工确认', tone: 'warn', known: true });
  deepStrictEqual(originalityMeta('unknown'), { label: '未完成检查', tone: 'muted', known: true });
  deepStrictEqual(originalityMeta('unchecked'), { label: '未检查', tone: 'muted', known: true });
  deepStrictEqual(originalityMeta('passed'), { label: '通过', tone: 'ok', known: true });
});

// ---------- 2. unknown ≠ passed ----------
test('unknown 与 unchecked 都不得显示成「通过」，且两者可辨', () => {
  const unknown = originalityMeta('unknown');
  const unchecked = originalityMeta('unchecked');
  const passed = originalityMeta('passed');
  ok(unknown.label !== '通过' && unchecked.label !== '通过', '都不能是「通过」');
  ok(unknown.label !== unchecked.label, `两者必须可辨：${unknown.label} / ${unchecked.label}`);
  strictEqual(passed.label, '通过');
  // 未知取值不臆测成通过
  const weird = originalityMeta('high');
  strictEqual(weird.known, false);
  ok(weird.label.includes('high') && weird.label.includes('unknown'), weird.label);
  strictEqual(originalityMeta(null).label, '未知');
  // 没有任何值叫 high → 后端把 high 落成 blocked
  strictEqual(ORIGINALITY_META.high, undefined);
});

// ---------- 3. 创建门禁 ----------
test('创建门禁：blocked / unknown 禁用并给原因；review 需二次确认', () => {
  strictEqual(canCreateFromOriginality('blocked'), false);
  strictEqual(canCreateFromOriginality('unknown'), false);
  strictEqual(canCreateFromOriginality('review'), true);
  strictEqual(canCreateFromOriginality('passed'), true);
  strictEqual(canCreateFromOriginality('unchecked'), true);
  strictEqual(needsOriginalityConfirm('review'), true);
  strictEqual(needsOriginalityConfirm('passed'), false);
  strictEqual(ORIGINALITY_BLOCK_TIP, '项目已因原创风险阻止创建');
  ok(reviewConfirmText().includes('需人工确认原创风险'));
  ok(reviewConfirmText().includes('仍要创建'));
});

// ---------- 4. 重复折叠 ----------
test('重复折叠：默认隐藏重复项，开关打开后带出并标记', () => {
  const items = [
    { id: 1, duplicate_of_id: null },
    { id: 2, duplicate_of_id: null },
    { id: 3, duplicate_of_id: 1 },
    { id: 4, duplicate_of_id: 2 },
  ];
  const { canonical, duplicates } = splitDuplicates(items);
  deepStrictEqual(canonical.map(i => i.id), [1, 2]);
  deepStrictEqual(duplicates.map(i => i.id), [3, 4]);
  strictEqual(duplicateLabel(items[2]), '与 #1 重复');
  strictEqual(duplicateLabel(items[0]), '', 'canonical 不标重复');
  strictEqual(duplicateLabel({ duplicate_of_id: '' }), '');
  deepStrictEqual(splitDuplicates(null), { canonical: [], duplicates: [] });
});

// ---------- 5. 409 兜底 ----------
test('409 兜底：识别后端真实 code 并取原因', () => {
  const high = parseOriginalityError({
    detail: {
      detail: '原创风险高：已发现同要素作品，禁止建项目/付费生成',
      code: 'ITEM_ORIGINALITY_HIGH', item_id: 7, originality_status: 'blocked',
      risk_level: 'high', check_id: 12, duplicate_of_id: null,
    },
  });
  strictEqual(high.blocked, true);
  strictEqual(high.code, 'ITEM_ORIGINALITY_HIGH');
  strictEqual(high.status, 'blocked');
  strictEqual(high.riskLevel, 'high');
  ok(high.reason.includes('原创风险高'), high.reason);

  strictEqual(parseOriginalityError({ detail: { code: 'ITEM_ORIGINALITY_REVIEW' } }).code, 'ITEM_ORIGINALITY_REVIEW');
  strictEqual(parseOriginalityError({ detail: { code: 'ORIGINALITY_UNKNOWN' } }).blocked, true);
  // 非原创 409（一条灵感只能建一个项目）不算
  strictEqual(parseOriginalityError({ detail: '该灵感已淘汰或已被替代，不能再创建项目' }).blocked, false);
  strictEqual(parseOriginalityError(null).blocked, false);
});

// ---------- 6. 风险详情 ----------
test('风险详情：后端返回什么显示什么；没有证据提示未执行外部检索', () => {
  const withHits = parseOriginalityDetail({
    check_id: 3, gate_scope: 'project', checked_at: '2026-12-16 10:00:00', status: 'blocked',
    risk_level: 'high', score: 0.82, model: 'x', prompt_version: 'v1',
    elements: { costume: '青色襕衫' }, queries: ['q1'], hits: [{ title: '某剧', platform: '抖音', url: 'https://x' }],
  });
  strictEqual(withHits.present, true);
  strictEqual(withHits.hasEvidence, true);
  strictEqual(withHits.hits.length, 1);
  strictEqual(withHits.checkedAt, '2026-12-16 10:00:00');
  strictEqual(withHits.riskLevel, 'high');

  const empty = parseOriginalityDetail({ status: 'unknown' });
  strictEqual(empty.hasEvidence, false, '无证据 → 界面显示「未执行外部检索」');
  strictEqual(parseOriginalityDetail(null).present, false);
});

// ================= W254 返工 R1 =================

test('R1：blocked / unknown 时两类创建按钮都禁用且提示各归其位', () => {
  const blocked = createGate('blocked');
  strictEqual(blocked.disabled, true);
  strictEqual(blocked.tip, '项目已因原创风险阻止创建');
  const unknown = createGate('unknown');
  strictEqual(unknown.disabled, true);
  strictEqual(unknown.tip, '原创检查未能完成，请先重跑检查');
});

test('R1：review 禁用且不再弹注定失败的确认框', () => {
  const g = createGate('review');
  strictEqual(g.disabled, true);
  strictEqual(g.tip, '需人工确认原创风险，确认入口待后端上线');
});

test('R1：命中要素用中文标签键值行，无花括号/引号', () => {
  const lines = formatElements({ costume: '青色襕衫', setting: '宗门大殿', weird_key: '原样值' });
  deepStrictEqual(lines, [
    { label: '服化', value: '青色襕衫' },
    { label: '场景', value: '宗门大殿' },
    { label: 'weird_key', value: '原样值' },
  ]);
  const text = lines.map(l => `${l.label}：${l.value}`).join('\n');
  ok(!text.includes('{') && !text.includes('}'), text);
  ok(!text.includes('"') && !text.includes("'"), text);
  // 全部 8 个已知键都有中文标签
  for (const k of ['costume', 'setting', 'prop', 'identity', 'desire', 'conflict', 'world_rule', 'combo']) {
    ok(ORIGINALITY_ELEMENT_LABEL[k], k);
  }
});

test('R1：要素/检索式最多展开一层，仍嵌套就提示结构复杂', () => {
  // 数组（原始值）→ 顿号连接
  strictEqual(formatElements({ prop: ['玉佩', '长剑'] })[0].value, '玉佩、长剑');
  // 对象一层 → 键值；键也走中文标签
  strictEqual(formatElements({ combo: { costume: '青衫', setting: '大殿' } })[0].value, '服化：青衫；场景：大殿');
  // 两层嵌套 → 不倾倒 JSON
  strictEqual(formatElements({ combo: { a: { b: 1 } } })[0].value, COMPLEX_TEXT);
  strictEqual(formatElements({ prop: [{ a: 1 }] })[0].value, COMPLEX_TEXT);

  // 检索式：每条一行纯文本
  deepStrictEqual(formatQueries(['青色襕衫 宗门大殿', '养猪 逆袭']), ['青色襕衫 宗门大殿', '养猪 逆袭']);
  const q = formatQueries([{ q: '关键词', engine: 'bing' }]);
  strictEqual(q.length, 1);
  ok(!q[0].includes('{') && !q[0].includes('"'), q[0]);
  deepStrictEqual(formatQueries(null), []);
  strictEqual(formatQueries('单条')[0], '单条');
});

test('R1：徽标类名带 whitespace-nowrap（文字不得换行溢出）', () => {
  const cls = originalityChipClass();
  ok(cls.includes('whitespace-nowrap'), cls);
  ok(cls.includes('chip'), cls);
});

// ================= W261 返工 R2 =================

test('R2：六种取值的门禁结果（unchecked 必须可点）', () => {
  deepStrictEqual(createGate('passed'), { disabled: false, tip: '' });
  deepStrictEqual(createGate('unchecked'), {
    disabled: false, tip: '首次创建时会自动做原创检查，未通过将被拦截',
  });
  deepStrictEqual(createGate('blocked'), { disabled: true, tip: '项目已因原创风险阻止创建' });
  deepStrictEqual(createGate('unknown'), { disabled: true, tip: '原创检查未能完成，请先重跑检查' });
  deepStrictEqual(createGate('review'), { disabled: true, tip: '需人工确认原创风险，确认入口待后端上线' });
  // 其它未知取值 fail-closed
  strictEqual(createGate('weird_new_status').disabled, true);
  strictEqual(createGate('').disabled, true);
  strictEqual(createGate(null).disabled, true);
});

test('R2：unchecked 徽标仍是灰色「未检查」，不是绿色「通过」', () => {
  const m = originalityMeta('unchecked');
  strictEqual(m.label, '未检查');
  strictEqual(m.tone, 'muted');
  ok(m.label !== '通过');
});

test('R2：409 兜底覆盖三种真实 code 与重复条目', () => {
  for (const code of ['ITEM_ORIGINALITY_HIGH', 'ITEM_ORIGINALITY_REVIEW', 'ORIGINALITY_UNKNOWN', 'ITEM_DUPLICATE']) {
    const r = parseOriginalityError({ detail: { detail: '被拦', code } });
    strictEqual(r.blocked, true, code);
    strictEqual(r.code, code);
  }
  // 非闸门 409 不进红条
  strictEqual(parseOriginalityError({ detail: '该灵感已淘汰或已被替代，不能再创建项目' }).blocked, false);
});
