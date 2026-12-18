/**
 * W254 灵感原创风险展示与重复折叠 纯逻辑回归。
 * 纯 node：`node --test tests/drama-originality.test.mjs`
 * 逻辑与 frontend/src/lib/drama.ts 同源（内联镜像）。
 */
import { deepStrictEqual, ok, strictEqual } from 'node:assert';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

const ORIGINALITY_META = {
  blocked: { label: '原创风险', tone: 'bad' },
  review: { label: '需人工确认', tone: 'warn' },
  unknown: { label: '未完成检查', tone: 'muted' },
  unchecked: { label: '未检查', tone: 'idle' },
  passed: { label: '已查·未发现重合', tone: 'neutral' },
};
function originalityMeta(status) {
  const key = String(status ?? '').trim();
  const hit = ORIGINALITY_META[key];
  if (hit) return { ...hit, known: true };
  return { label: key ? `${key}（unknown）` : '未知', tone: 'muted', known: false };
}
// --- mirror of lib/drama.ts toneChipStyle（只看原创徽标用得到的分支） ---
function toneChipStyle(tone) {
  if (tone === 'warn') return { background: 'rgba(var(--status-warn-bg),0.14)', color: 'rgb(var(--status-warn-fg))' };
  if (tone === 'bad') return { background: 'rgba(var(--status-error-bg),0.12)', color: 'rgb(var(--status-error-fg))' };
  if (tone === 'neutral') return { background: 'rgba(var(--ink-600),0.22)', color: 'rgb(var(--ink-700))' };
  if (tone === 'idle') return { background: 'transparent', color: 'rgb(var(--ink-600))', ring: 'inset 0 0 0 1px rgb(var(--ink-600))' };
  return { background: 'rgba(var(--status-muted-bg),0.12)', color: 'rgb(var(--status-muted-fg))' };
}
// --- mirror of lib/drama.ts originalityChipStyle ---
function originalityChipStyle(status) {
  const s = toneChipStyle(originalityMeta(status).tone);
  return s.ring ? { background: s.background, color: s.color, boxShadow: s.ring } : { background: s.background, color: s.color };
}
const PASSED_TOOLTIP = '机器仅在检索结果中比对，未发现重合不代表内容原创；正式使用前建议人工确认。';
function originalityCoverage(d) {
  const basis = d.evidenceBasis ? `正文 ${d.evidenceBasis.fulltext} 篇 · 摘要 ${d.evidenceBasis.snippet} 条` : '未提供';
  const parts = [`检索 ${d.queries.length} 次`, `比对 ${d.hits.length} 个 URL`, `判定依据：${basis}`];
  return `覆盖范围：${parts.join(' · ')}。未覆盖：检索库之外的内容。`;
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
  // 真实后端键（originality.py OriginalityElements）
  title_core: '标题内核', protagonist_identity: '主角身份', core_conflict: '核心冲突',
  world_rule: '世界规则', key_prop: '关键道具', unique_combination: '独特组合',
  proper_nouns: '专有名词', era: '时代背景',
  // 旧键（历史证据行）
  costume: '服化', setting: '场景', identity: '身份', desire: '欲望', conflict: '冲突',
  prop: '道具', combo: '独特组合',
};
const COMPLEX_TEXT = '（结构复杂，无法展开）';
const EMPTY_VALUE_TEXT = '（未提供）';
const NO_QUERIES_TEXT = '未执行外部检索：本次检查没有检索式';
function isPlain(v) { return v == null || ['string', 'number', 'boolean'].includes(typeof v); }
function plainText(v) { const s = String(v ?? '').trim(); return s ? s : EMPTY_VALUE_TEXT; }
function oneLevelText(v) {
  if (isPlain(v)) return plainText(v);
  if (Array.isArray(v)) {
    if (v.length === 0) return EMPTY_VALUE_TEXT;
    if (v.every(isPlain)) return v.map(plainText).join('、');
    return COMPLEX_TEXT;
  }
  if (typeof v === 'object') {
    const entries = Object.entries(v);
    if (entries.length === 0) return EMPTY_VALUE_TEXT;
    if (entries.every(([, val]) => isPlain(val))) {
      return entries.map(([k, val]) => `${ORIGINALITY_ELEMENT_LABEL[k] || k}：${plainText(val)}`).join('；');
    }
    return COMPLEX_TEXT;
  }
  return COMPLEX_TEXT;
}
function formatElements(elements) {
  const obj = (elements && typeof elements === 'object' && !Array.isArray(elements)) ? elements : {};
  return Object.entries(obj).map(([k, v]) => ({ label: ORIGINALITY_ELEMENT_LABEL[k] || k, value: oneLevelText(v) }));
}
const QUERY_VARIANT_PREVIEW = 3;
function queryVariantText(terms) {
  const list = Array.isArray(terms) ? terms.map(t => String(t ?? '').trim()).filter(Boolean) : [];
  if (!list.length) return '';
  const head = list.slice(0, QUERY_VARIANT_PREVIEW).join(' ｜ ');
  return list.length > QUERY_VARIANT_PREVIEW
    ? `另发 ${list.length} 条变体（含 ${head}）`
    : `另发 ${list.length} 条变体：${head}`;
}
function formatQueryItems(queries) {
  const arr = Array.isArray(queries) ? queries : (queries == null ? [] : [queries]);
  const out = [];
  for (const q of arr) {
    if (q && typeof q === 'object' && !Array.isArray(q)) {
      // 只认「检索词」语义的字段；layer/ok 这类元数据不能当检索词显示
      const main = [q.query, q.text, q.q, q.query_text]
        .map(v => String(v ?? '').trim()).find(Boolean)
        || oneLevelText(q);
      const text = String(main ?? '').trim();
      if (!text || text === EMPTY_VALUE_TEXT) continue;
      out.push({ text, variants: queryVariantText(q.search_terms) });
      continue;
    }
    const text = oneLevelText(q);
    if (!text || text === EMPTY_VALUE_TEXT) continue;
    out.push({ text, variants: '' });
  }
  return out;
}
function formatQueries(queries) { return formatQueryItems(queries).map(q => q.text); }
function createGate(status) {
  const key = String(status ?? '').trim();
  if (key === 'passed') return { disabled: false, tip: '' };
  if (key === 'unchecked') return { disabled: false, tip: '首次创建时会自动做原创检查，发现风险将被拦截' };
  if (key === 'blocked') return { disabled: true, tip: '项目已因原创风险阻止创建' };
  if (key === 'unknown') return { disabled: true, tip: '原创检查未能完成，请先重跑检查' };
  if (key === 'review') return { disabled: false, tip: '该条目被判为需人工确认原创风险' };
  return { disabled: true, tip: '项目已因原创风险阻止创建' };
}
function originalityChipClass() { return 'chip !py-0.5 !px-1.5 text-[10.5px] whitespace-nowrap shrink-0'; }

const FORCE_REASON_MAX = 200;
function forceReasonCheck(raw) {
  const reason = String(raw ?? '').trim();
  const remaining = FORCE_REASON_MAX - reason.length;
  if (!reason) return { ok: false, reason, remaining: FORCE_REASON_MAX, error: '请填写理由：为什么判断可以继续' };
  if (reason.length > FORCE_REASON_MAX) {
    return { ok: false, reason, remaining, error: `理由超长 ${reason.length - FORCE_REASON_MAX} 字（上限 ${FORCE_REASON_MAX}）` };
  }
  return { ok: true, reason, remaining, error: '' };
}
function forceReasonErrorText(body) {
  const nested = (body?.detail && typeof body.detail === 'object') ? body.detail : null;
  const code = String(nested?.code || body?.code || '');
  if (code === 'ORIGINALITY_FORCE_REASON_REQUIRED') return { hit: true, code, text: '必须填写人工确认理由' };
  if (code === 'ORIGINALITY_FORCE_REASON_TOO_LONG') return { hit: true, code, text: `理由超过 ${FORCE_REASON_MAX} 字上限` };
  return { hit: false, code, text: '' };
}
// ---------- W296 R14：机器未发现重合 → 必须人工确认（与 lib/drama.ts 同源镜像） ----------
function needsHumanConfirm(item) { return !!item && item.needs_human_confirm === true; }
function confirmKindOf(status) { return String(status ?? '').trim() === 'review' ? 'review' : 'machine_passed'; }
const MACHINE_PASSED_CONFIRM_TITLE = '机器未发现重合，但这不等于确认原创，请人工确认后再创建';
const MACHINE_PASSED_CONFIRM_DESC = '机器只在检索结果里比对过，没找到重合不等于内容原创。请写明你已人工核对、可以继续创建的理由，确认后才会创建项目。';
const CONFIRM_REQUIRED_CODE = 'ITEM_ORIGINALITY_CONFIRM_REQUIRED';
const CONFIRM_REQUIRED_HINT = '请确认后再创建';

// ---------- W270 R5：理由提示三态 + 409 后同步真实状态（与 lib/drama.ts 同源镜像） ----------
function reasonHintState(ok, touched) {
  if (ok) return 'none';
  return touched ? 'error' : 'hint';
}
const GATE_SYNC_CODES = ['ITEM_ORIGINALITY_HIGH', 'ITEM_ORIGINALITY_REVIEW', 'ORIGINALITY_UNKNOWN'];
function shouldSyncAfterGate(code) { return GATE_SYNC_CODES.includes(String(code ?? '').trim()); }
const GATE_SYNC_STALE_TIP = '状态可能已变化，请刷新页面';
const GATE_SYNC_REVIEW_TIP = '当前仍为「需人工确认」，可补充更完整的理由后重试';
function gateSyncNotice(synced, needsConfirm) {
  if (!synced) return GATE_SYNC_STALE_TIP;
  return needsConfirm ? GATE_SYNC_REVIEW_TIP : '';
}

// ---------- W273 R6：建项目中途失败（后端已回滚）的统一错误体（与 lib/drama.ts 同源镜像） ----------
const PROJECT_CREATE_FAILED_CODE = 'PROJECT_CREATE_FAILED';
const PROJECT_CREATE_FAILED_TEXT = '创建失败，未写入任何数据（已回滚），请重试或联系维护';
function parseCreateFailure(body) {
  const nested = (body?.detail && typeof body.detail === 'object') ? body.detail : null;
  const code = String(nested?.code || body?.code || '');
  const reason = String(
    (typeof body?.detail === 'string' ? body.detail : '')
    || (typeof nested?.detail === 'string' ? nested.detail : '')
    || (typeof nested?.message === 'string' ? nested.message : '')
    || ''
  );
  if (code === PROJECT_CREATE_FAILED_CODE) return { hit: true, code, text: PROJECT_CREATE_FAILED_TEXT, reason };
  return { hit: false, code, text: '', reason };
}

function parseOriginalityDetail(raw) {
  const o = (raw && typeof raw === 'object') ? raw : null;
  const elements = (o?.elements && typeof o.elements === 'object') ? o.elements : {};
  const queries = Array.isArray(o?.queries) ? o.queries : [];
  const hits = Array.isArray(o?.hits) ? o.hits : [];
  const score = o?.score;
  const eb = (o?.evidence_basis && typeof o.evidence_basis === 'object') ? o.evidence_basis : null;
  return {
    present: !!o,
    status: String(o?.status || ''), riskLevel: String(o?.risk_level || ''),
    score: score == null ? '' : String(score),
    model: String(o?.model || ''), promptVersion: String(o?.prompt_version || ''),
    checkedAt: String(o?.checked_at || ''), error: String(o?.error || ''),
    elements, queries, hits,
    hasEvidence: hits.length > 0 || queries.length > 0 || Object.keys(elements).length > 0,
    evidenceBasis: eb ? { fulltext: Math.max(0, Math.round(Number(eb.fulltext) || 0)), snippet: Math.max(0, Math.round(Number(eb.snippet) || 0)) } : null,
  };
}

// ---------- 1. 五种徽标映射 ----------
test('徽标映射：五种状态各有文案与语气', () => {
  deepStrictEqual(originalityMeta('blocked'), { label: '原创风险', tone: 'bad', known: true });
  deepStrictEqual(originalityMeta('review'), { label: '需人工确认', tone: 'warn', known: true });
  deepStrictEqual(originalityMeta('unknown'), { label: '未完成检查', tone: 'muted', known: true });
  deepStrictEqual(originalityMeta('unchecked'), { label: '未检查', tone: 'idle', known: true });
  deepStrictEqual(originalityMeta('passed'), { label: '已查·未发现重合', tone: 'neutral', known: true });
});

// ---------- 2. unknown ≠ passed ----------
test('unknown 与 unchecked 都不得显示成「未发现重合」，且两者可辨', () => {
  const unknown = originalityMeta('unknown');
  const unchecked = originalityMeta('unchecked');
  const passed = originalityMeta('passed');
  ok(unknown.label !== '已查·未发现重合' && unchecked.label !== '已查·未发现重合', '都不能是「未发现重合」');
  ok(unknown.label !== unchecked.label, `两者必须可辨：${unknown.label} / ${unchecked.label}`);
  strictEqual(passed.label, '已查·未发现重合');
  // 未知取值不臆测成「未发现重合」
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

test('R1：review 不再弹注定失败的确认框（改为原位确认区）', () => {
  const g = createGate('review');
  strictEqual(g.disabled, false, 'force 上线后 review 可点');
  strictEqual(g.tip, '该条目被判为需人工确认原创风险');
  strictEqual(needsHumanConfirm({ needs_human_confirm: true }), true);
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
    disabled: false, tip: '首次创建时会自动做原创检查，发现风险将被拦截',
  });
  deepStrictEqual(createGate('blocked'), { disabled: true, tip: '项目已因原创风险阻止创建' });
  deepStrictEqual(createGate('unknown'), { disabled: true, tip: '原创检查未能完成，请先重跑检查' });
  deepStrictEqual(createGate('review'), { disabled: false, tip: '该条目被判为需人工确认原创风险' });
  // 其它未知取值 fail-closed
  strictEqual(createGate('weird_new_status').disabled, true);
  strictEqual(createGate('').disabled, true);
  strictEqual(createGate(null).disabled, true);
});

test('R2：unchecked 徽标仍是灰色「未检查」，不是「未发现重合」也不是绿色', () => {
  const m = originalityMeta('unchecked');
  strictEqual(m.label, '未检查');
  strictEqual(m.tone, 'idle');
  ok(m.label !== '已查·未发现重合');
  ok(!toneChipStyle(m.tone).background.includes('success'), 'unchecked 不得用绿色');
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

// ================= W266 R3 review 确认入口 =================

test('R3：blocked / unknown 仍禁用，且绝不出现确认区', () => {
  for (const st of ['blocked', 'unknown']) {
    strictEqual(createGate(st).disabled, true, `${st} 必须禁用`);
    strictEqual(needsHumanConfirm({ needs_human_confirm: false }), false, `${st} 不得有确认区`);
  }
  // 前端只认 needs_human_confirm === true，其它值一律不当成需要确认
  for (const v of [false, undefined, null, 'true', 1, 0, '']) {
    strictEqual(needsHumanConfirm({ needs_human_confirm: v }), false, `${String(v)} 不得有确认区`);
  }
  strictEqual(needsHumanConfirm(null), false);
  strictEqual(needsHumanConfirm(undefined), false);
});

test('R3：理由校验——空/全空白不可提交，去首尾空白后计数', () => {
  const empty = forceReasonCheck('');
  strictEqual(empty.ok, false);
  ok(empty.error.includes('请填写理由'), empty.error);
  strictEqual(empty.remaining, FORCE_REASON_MAX);

  const blank = forceReasonCheck('   \n\t  ');
  strictEqual(blank.ok, false, '全空白等同为空');

  const valid = forceReasonCheck('  已人工核对，仅共享母题  ');
  strictEqual(valid.ok, true);
  strictEqual(valid.reason, '已人工核对，仅共享母题', '提交前去掉首尾空白');
  strictEqual(valid.remaining, FORCE_REASON_MAX - valid.reason.length);

  const full = forceReasonCheck('x'.repeat(FORCE_REASON_MAX));
  strictEqual(full.ok, true);
  strictEqual(full.remaining, 0);
});

test('R3：理由超长不可提交并给出超出字数', () => {
  const over = forceReasonCheck('x'.repeat(FORCE_REASON_MAX + 5));
  strictEqual(over.ok, false);
  strictEqual(over.remaining, -5);
  ok(over.error.includes('超长 5 字'), over.error);
});

test('R3：后端 422 的 force 理由错误翻成中文', () => {
  const req = forceReasonErrorText({ detail: { detail: '人工放行原创 review 必须填写 reason', code: 'ORIGINALITY_FORCE_REASON_REQUIRED' } });
  strictEqual(req.hit, true);
  strictEqual(req.code, 'ORIGINALITY_FORCE_REASON_REQUIRED');
  strictEqual(req.text, '必须填写人工确认理由');

  const long = forceReasonErrorText({ detail: { code: 'ORIGINALITY_FORCE_REASON_TOO_LONG' } });
  strictEqual(long.hit, true);
  ok(long.text.includes('200'), long.text);

  strictEqual(forceReasonErrorText({ detail: { code: 'SOMETHING_ELSE' } }).hit, false);
  strictEqual(forceReasonErrorText(null).hit, false);
});

test('R3：blocked / unknown 即便带 force 也仍是 409（后端语义）', () => {
  // 前端不提供放行入口；后端 409 仍按 code 显示
  for (const [status, code] of [['blocked', 'ITEM_ORIGINALITY_HIGH'], ['unknown', 'ORIGINALITY_UNKNOWN']]) {
    const r = parseOriginalityError({ detail: { detail: '被拦', code, originality_status: status } });
    strictEqual(r.blocked, true);
    strictEqual(r.code, code);
    strictEqual(r.status, status);
  }
});

// ================= W270 R5 状态同步 =================

test('R5：初始不显示红字——未触碰时只是灰色提示，触碰后才转红，理由合格则不显示', () => {
  // 一打开确认区（理由为空、用户什么都没做）：只能是灰色提示，不能是错误
  strictEqual(reasonHintState(false, false), 'hint');
  // 点过一次「确认并创建」/ 失焦且为空之后：才转红
  strictEqual(reasonHintState(false, true), 'error');
  // 理由填好：红字消失（触碰标记保留也不影响）
  strictEqual(reasonHintState(true, true), 'none');
  strictEqual(reasonHintState(true, false), 'none');
  // 灰与红是同一句文案，只是语气不同
  const empty = forceReasonCheck('');
  ok(empty.error.includes('请填写理由'), empty.error);
});

test('R5：409 之后按 code 判定是否重新拉详情（每个 409 只同步一次）', () => {
  // 闸门跑完会落库的三种 code → 必须重新拉详情
  strictEqual(shouldSyncAfterGate('ITEM_ORIGINALITY_HIGH'), true);
  strictEqual(shouldSyncAfterGate('ITEM_ORIGINALITY_REVIEW'), true);
  strictEqual(shouldSyncAfterGate('ORIGINALITY_UNKNOWN'), true);
  // 重复条目在跑检查之前就抛错，不改库里的状态 → 不刷新
  strictEqual(shouldSyncAfterGate('ITEM_DUPLICATE'), false);
  // 非原创闸门的 409、空 code、未知 code → 不刷新
  strictEqual(shouldSyncAfterGate(''), false);
  strictEqual(shouldSyncAfterGate(null), false);
  strictEqual(shouldSyncAfterGate('SOMETHING_ELSE'), false);
  // 判定是纯函数：同一个 409 多次求值结果一致（组件里每个 409 只调用一次同步）
  strictEqual(shouldSyncAfterGate('ITEM_ORIGINALITY_HIGH'), shouldSyncAfterGate('ITEM_ORIGINALITY_HIGH'));
});

test('R5：同步后的真实状态驱动门禁——blocked 收起确认区并禁用，需人工确认则保留', () => {
  // 同步为 blocked：两类按钮禁用、无确认区
  strictEqual(createGate('blocked').disabled, true);
  strictEqual(needsHumanConfirm({ needs_human_confirm: false }), false);
  // 同步为 unknown：同样禁用、无确认区
  strictEqual(createGate('unknown').disabled, true);
  strictEqual(needsHumanConfirm({ needs_human_confirm: false }), false);
  // 同步后仍需人工确认：确认区保留，按钮可点（走确认区）
  strictEqual(createGate('review').disabled, false);
  strictEqual(needsHumanConfirm({ needs_human_confirm: true }), true);
});

test('R5：刷新失败必须明说「状态可能已变化，请刷新页面」，不静默', () => {
  strictEqual(gateSyncNotice(false, false), GATE_SYNC_STALE_TIP);
  strictEqual(gateSyncNotice(false, true), GATE_SYNC_STALE_TIP);
  ok(GATE_SYNC_STALE_TIP.includes('刷新页面'), GATE_SYNC_STALE_TIP);
  // 同步成功且仍需人工确认：给下一步
  strictEqual(gateSyncNotice(true, true), GATE_SYNC_REVIEW_TIP);
  ok(GATE_SYNC_REVIEW_TIP.includes('补充更完整的理由'), GATE_SYNC_REVIEW_TIP);
  // 同步成功且不再需要确认（blocked / unknown）：徽标与禁用按钮自己说明，不再多嘴
  strictEqual(gateSyncNotice(true, false), '');
});

// ================= W273 R6 建项目失败错误体 =================

test('R6：PROJECT_CREATE_FAILED → 固定中文文案，不得带原创风险字样', () => {
  // 后端真实形状（W272）：HTTP 500 + {detail: {detail, code}}
  const real = parseCreateFailure({
    detail: { detail: '创建项目失败，未写入任何数据（可重试）', code: 'PROJECT_CREATE_FAILED' },
  });
  strictEqual(real.hit, true);
  strictEqual(real.code, 'PROJECT_CREATE_FAILED');
  strictEqual(real.text, PROJECT_CREATE_FAILED_TEXT);
  ok(real.text.includes('已回滚') && real.text.includes('联系维护'), real.text);
  ok(!real.text.includes('原创') && !real.text.includes('风险'), '建项目失败与原创风险语义不同，文案不许混');
  // 任务描述里的形状 {detail: {code, message}} 同样命中
  const alt = parseCreateFailure({ detail: { code: 'PROJECT_CREATE_FAILED', message: '创建项目失败' } });
  strictEqual(alt.hit, true);
  strictEqual(alt.text, PROJECT_CREATE_FAILED_TEXT);
});

test('R6：未知 code → 不命中固定文案，原样给出真实 code 与原文原因；无 code 不误判', () => {
  const unknown = parseCreateFailure({ detail: { code: 'SOMETHING_NEW', message: '数据库连接超时' } });
  strictEqual(unknown.hit, false, '未知 code 不得套用固定文案');
  strictEqual(unknown.code, 'SOMETHING_NEW');
  strictEqual(unknown.reason, '数据库连接超时');
  strictEqual(unknown.text, '');

  // 原创闸门的 code 归原创分支处理，这里不命中（也不吞 code）
  const gate = parseCreateFailure({ detail: { detail: '原创风险高', code: 'ITEM_ORIGINALITY_HIGH' } });
  strictEqual(gate.hit, false);
  strictEqual(gate.code, 'ITEM_ORIGINALITY_HIGH');

  // 裸字符串 detail 的 409（重复创建 / 已淘汰）：没有 code，不能误判成建项目失败
  const bare = parseCreateFailure({ detail: '该灵感已创建小说项目，不能重复创建另一类型' });
  strictEqual(bare.hit, false);
  strictEqual(bare.code, '');
  strictEqual(bare.reason, '该灵感已创建小说项目，不能重复创建另一类型');

  strictEqual(parseCreateFailure(null).hit, false);
  strictEqual(parseCreateFailure({}).code, '');
});

// ================= W276 R7 真实数据缺陷修复 =================

const REAL_ELEMENT_KEYS = {
  title_core: '标题内核', protagonist_identity: '主角身份', core_conflict: '核心冲突',
  world_rule: '世界规则', key_prop: '关键道具', unique_combination: '独特组合',
  proper_nouns: '专有名词', era: '时代背景',
};
const LEGACY_ELEMENT_KEYS = {
  costume: '服化', setting: '场景', identity: '身份', desire: '欲望', conflict: '冲突',
  prop: '道具', combo: '独特组合',
};

test('R7：命中要素键名覆盖真实后端 8 键 + 旧 7 键，全部是中文标签', () => {
  for (const [k, label] of Object.entries({ ...REAL_ELEMENT_KEYS, ...LEGACY_ELEMENT_KEYS })) {
    strictEqual(ORIGINALITY_ELEMENT_LABEL[k], label, k);
  }
  // 真实形状的一行数据：8 行全部中文标签，没有任何英文键名
  const lines = formatElements({
    title_core: '千秋契·玉符万年', protagonist_identity: '底层散修少年齐衍', core_conflict: '时空错位',
    world_rule: '玉符可跨万年对话', key_prop: '通讯玉符', unique_combination: '修仙 + 跨时空通讯',
    proper_nouns: ['慕真人', '齐衍'], era: '架空修仙',
  });
  strictEqual(lines.length, 8);
  deepStrictEqual(lines.map(l => l.label), Object.values(REAL_ELEMENT_KEYS));
  for (const l of lines) ok(!/^[A-Za-z_]+$/.test(l.label), `标签不能是英文键名：${l.label}`);
  // 数组用「、」连接
  strictEqual(lines[6].value, '慕真人、齐衍');
  // 未知键仍原样显示键名（不加引号、不加大括号）
  deepStrictEqual(formatElements({ weird_key: '原样值' }), [{ label: 'weird_key', value: '原样值' }]);
});

test('R7：空值 / 空数组 / 空对象 / 纯空白 → 「（未提供）」，不出现「键：」后面空白', () => {
  const lines = formatElements({
    proper_nouns: [], era: '', title_core: '   ', key_prop: null, world_rule: {}, core_conflict: ['', '  '],
  });
  for (const l of lines) {
    ok(l.value.length > 0, `${l.label} 的值不能为空`);
    ok(!`${l.label}：${l.value}`.endsWith('：'), `${l.label}：后面不能空白`);
  }
  strictEqual(lines[0].value, EMPTY_VALUE_TEXT);
  strictEqual(lines[1].value, EMPTY_VALUE_TEXT);
  strictEqual(lines[2].value, EMPTY_VALUE_TEXT);
  strictEqual(lines[3].value, EMPTY_VALUE_TEXT);
  strictEqual(lines[4].value, EMPTY_VALUE_TEXT);
  strictEqual(lines[5].value, `${EMPTY_VALUE_TEXT}、${EMPTY_VALUE_TEXT}`);
  // 嵌套对象里的空值同样不空白
  strictEqual(formatElements({ combo: { costume: '青衫', setting: '' } })[0].value, `服化：青衫；场景：${EMPTY_VALUE_TEXT}`);
  // 检索式里的空条目直接丢掉
  deepStrictEqual(formatQueries(['', null, '  ', '有效检索式']), ['有效检索式']);
  // 没有检索式时抽屉里要明说
  ok(NO_QUERIES_TEXT.includes('未执行外部检索') && NO_QUERIES_TEXT.includes('没有检索式'), NO_QUERIES_TEXT);
});

test('R7：详情页原创徽标必须用 drama 的 toneChipStyle（防止再次引错）', () => {
  // 语义层：blocked 的 tone 是 bad；drama 的 toneChipStyle 有 bad → 红，inspiration 的没有，会落到 muted（灰）
  strictEqual(originalityMeta('blocked').tone, 'bad');
  const dramaLib = readFileSync(new URL('../src/lib/drama.ts', import.meta.url), 'utf8');
  ok(/if \(tone === 'bad'\) return \{ background: 'rgba\(var\(--status-error-bg\),0\.12\)'/.test(dramaLib),
    'drama.toneChipStyle 必须有 bad → status-error');
  const inspLib = readFileSync(new URL('../src/lib/inspiration.ts', import.meta.url), 'utf8');
  const inspFn = inspLib.slice(inspLib.indexOf('export function toneChipStyle'), inspLib.indexOf('export function toneChipStyle') + 700);
  ok(!inspFn.includes("'bad'"), 'inspiration.toneChipStyle 没有 bad（这正是详情页变灰的原因）');

  // 源码层：详情页只允许用 dramaTone 渲染原创徽标；其它 chip 仍用 inspiration 的 toneChipStyle
  const src = readFileSync(new URL('../src/components/InspirationDetailPage.tsx', import.meta.url), 'utf8');
  ok(/originalityChipStyle/.test(src) && /from '@\/lib\/drama'/.test(src), '必须从 @/lib/drama 引入 originalityChipStyle');
  ok(/const oStyle = originalityChipStyle\(originalityStatus\)/.test(src), '原创徽标必须用 originalityChipStyle(originalityStatus)');
  ok(!/dramaTone/.test(src), '不得再绕回 dramaTone（原创徽标统一走 originalityChipStyle）');
  ok(!/[^a-zA-Z]toneChipStyle\(oMeta\.tone/.test(src), '不得用 inspiration 的 toneChipStyle 渲染原创徽标');
  ok(/toneChipStyle\(meta\.tone\)/.test(src), 'StatusChip 仍用 inspiration 的 toneChipStyle（不要连带改坏）');
  ok(/toneChipStyle\(cred\.tone\)/.test(src), '来源可信度仍用 inspiration 的 toneChipStyle（不要连带改坏）');
  // 列表页同样用 drama 的
  const listSrc = readFileSync(new URL('../src/components/InspirationPage.tsx', import.meta.url), 'utf8');
  ok(/originalityChipStyle\(st0\)/.test(listSrc) && !/dramaTone/.test(listSrc), '列表页同样用 originalityChipStyle');
});

// ================= W284 R10 操作栏一致性与开关移除 =================

// --- mirror of lib/drama.ts createActionClass ---
function createActionClass(created, compact) {
  const width = compact ? 'flex-1 min-w-0 !py-1.5 !px-2 text-[12px]' : 'w-full';
  return `${created ? 'btn-ghost' : 'btn-primary'} ${width}`;
}
const SCORE_MODEL_NOTE = '以上为模型判断，非统计口径';
const SCORE_GAP_TIP = '当前是模型估计，真正的供给量统计尚未上线。';

test('R10：两个创建按钮同一样式——类名只由「是否已创建 / 是否紧凑」决定，与小说/漫剧无关', () => {
  // 同状态（都可用 / 都禁用）→ 两个按钮拿到完全相同的类名
  strictEqual(createActionClass(false, false), createActionClass(false, false));
  ok(createActionClass(false, false).includes('btn-primary') && createActionClass(false, false).includes('w-full'));
  // 吸底紧凑：同宽（flex-1）、同高（同 padding）
  ok(createActionClass(false, true).includes('flex-1') && createActionClass(false, true).includes('!py-1.5'));
  // 已创建（查看已有项目）保持 ghost
  ok(createActionClass(true, false).includes('btn-ghost') && !createActionClass(true, false).includes('btn-primary'));
  // 源码层：两个按钮都用 createActionClass，且 CreateActions 里不再有按目标区分的类名
  const src = readFileSync(new URL('../src/components/InspirationDetailPage.tsx', import.meta.url), 'utf8');
  const s = src.indexOf('function CreateActions');
  const block = src.slice(s, src.indexOf('/* ============================ 详情页主体', s));
  ok(/className=\{createActionClass\(novelCreated, !!compact\)\}/.test(block), '小说按钮必须用 createActionClass');
  ok(/className=\{createActionClass\(dramaCreated, !!compact\)\}/.test(block), '漫剧按钮必须用 createActionClass');
  ok(!/btn-primary/.test(block.replace(/createActionClass\([^)]*\)/g, '')), 'CreateActions 里不得再写死 btn-primary / btn-ghost 区分');
  // 次级操作保持原样
  ok(/className="btn-ghost w-full" onClick=\{\(\) => setEditing\(true\)\}/.test(src), '「编辑」保持 ghost');
});

test('R10：「显示被合并的条目」开关已移除，重复项仍默认折叠', () => {
  const src = readFileSync(new URL('../src/components/InspirationPage.tsx', import.meta.url), 'utf8');
  ok(!src.includes('显示被合并的条目'), '开关文案不得存在');
  ok(!/showDuplicates/.test(src), '开关状态不得存在');
  ok(!/include_duplicates\s*:/.test(src), '列表页不得再传 include_duplicates（默认只给 canonical）');
  ok(!/duplicateLabel/.test(src), '「与 #N 重复」标记不得存在');
  // 后端参数保留：api 层仍有 include_duplicates
  const api = readFileSync(new URL('../src/lib/api.ts', import.meta.url), 'utf8');
  ok(/include_duplicates\?: boolean/.test(api), '接口参数保留');
});

test('R10：评分卡标注「模型判断」+ 供给缺口 HelpTip，分数不删', () => {
  strictEqual(SCORE_MODEL_NOTE, '以上为模型判断，非统计口径');
  ok(SCORE_GAP_TIP.includes('模型估计') && SCORE_GAP_TIP.includes('尚未上线'), SCORE_GAP_TIP);
  const src = readFileSync(new URL('../src/components/InspirationDetailPage.tsx', import.meta.url), 'utf8');
  ok(/\{SCORE_MODEL_NOTE\}/.test(src), '评分卡必须显示标注');
  ok(/label === '供给缺口' \? <>供给缺口 <HelpTip title="供给缺口是什么">\{SCORE_GAP_TIP\}<\/HelpTip><\//.test(src), '供给缺口必须有 HelpTip');
  // 四项分数都还在
  for (const k of ['score_heat', 'score_competition', 'score_gap', 'score_feasibility']) ok(src.includes(k), k);
});

// ================= W290 R11 重新检查入口 =================

// --- mirror of lib/drama.ts W290 ---
function canRecheck(status) { const key = String(status ?? '').trim(); return key === 'unknown' || key === 'unchecked'; }
const RECHECK_BUTTON_TEXT = '重新检查';
const RECHECK_RUNNING_TEXT = '检查中…';
const RECHECK_FAILED_TEXT = '检查失败，请重试';
const RECHECK_UNKNOWN_HINT = '检索结果不足，无法判断，可重新检查';
function recheckErrorText(body) {
  const nested = (body?.detail && typeof body.detail === 'object') ? body.detail : null;
  const code = String(nested?.code || body?.code || '');
  const reason = String(nested?.reason || '');
  if (code === 'ORIGINALITY_RECHECK_NOT_ALLOWED') {
    return { hit: true, code, text: reason === 'manual_evidence' ? '该条目已有人工原创结论，机器不能覆盖' : '当前结论不允许重新检查' };
  }
  if (code === 'ORIGINALITY_RECHECK_IN_PROGRESS') return { hit: true, code, text: '检查正在进行中，请稍候' };
  if (code === 'ITEM_DUPLICATE') return { hit: true, code, text: '这是重复条目，请到原条目上检查' };
  return { hit: false, code, text: '' };
}
function recheckRetrySeconds(err) {
  const h = Number(err?.retryAfter);
  if (Number.isFinite(h) && h > 0) return Math.ceil(h);
  const b = Number(err?.body?.detail?.retry_after_seconds ?? err?.body?.retry_after_seconds);
  if (Number.isFinite(b) && b > 0) return Math.ceil(b);
  return null;
}
function recheckRetryText(seconds) { return `请 ${Math.max(1, Math.ceil(Number(seconds) || 0))} 秒后再试`; }

test('R11：只有 unknown / unchecked 显示「重新检查」，且是次按钮样式', () => {
  strictEqual(canRecheck('unknown'), true);
  strictEqual(canRecheck('unchecked'), true);
  for (const st of ['blocked', 'review', 'passed', '', 'weird', null, undefined]) {
    strictEqual(canRecheck(st), false, `${String(st)} 不得出现重新检查入口`);
  }
  const src = readFileSync(new URL('../src/components/InspirationDetailPage.tsx', import.meta.url), 'utf8');
  ok(/const showRecheck = canRecheck\(originalityStatus\)/.test(src), '入口必须由 canRecheck 决定');
  const s = src.indexOf('{showRecheck && (');
  const block = src.slice(s, src.indexOf('{dupLabel &&', s));
  ok(/btn-ghost/.test(block) && !/btn-primary/.test(block), '重新检查必须是次按钮（btn-ghost），不与创建按钮抢视觉');
  ok(/whitespace-nowrap shrink-0/.test(block), '按钮不换行、不挤压徽标');
  ok(/RECHECK_BUTTON_TEXT/.test(block) && /RECHECK_RUNNING_TEXT/.test(block), '常态与检查中文案');
});

test('R11：409 就地提示；429 读出 Retry-After 秒数并倒计时', () => {
  strictEqual(recheckErrorText({ detail: { code: 'ORIGINALITY_RECHECK_NOT_ALLOWED', reason: 'status_not_recheckable' } }).text, '当前结论不允许重新检查');
  strictEqual(recheckErrorText({ detail: { code: 'ORIGINALITY_RECHECK_NOT_ALLOWED', reason: 'manual_evidence' } }).text, '该条目已有人工原创结论，机器不能覆盖');
  strictEqual(recheckErrorText({ detail: { code: 'ORIGINALITY_RECHECK_IN_PROGRESS' } }).text, '检查正在进行中，请稍候');
  strictEqual(recheckErrorText({ detail: { code: 'ITEM_DUPLICATE' } }).hit, true);
  strictEqual(recheckErrorText({ detail: { code: 'SOMETHING_ELSE' } }).hit, false);
  strictEqual(recheckErrorText(null).hit, false);
  // 秒数：Retry-After 头优先，其次错误体；都没有就返回 null
  strictEqual(recheckRetrySeconds({ retryAfter: 7 }), 7);
  strictEqual(recheckRetrySeconds({ retryAfter: 7, body: { detail: { retry_after_seconds: 30 } } }), 7);
  strictEqual(recheckRetrySeconds({ retryAfter: null, body: { detail: { retry_after_seconds: 12 } } }), 12);
  strictEqual(recheckRetrySeconds({}), null);
  strictEqual(recheckRetryText(7), '请 7 秒后再试');
  ok(recheckRetryText(60).includes('60'), '必须把秒数读出来');
  // 源码层：429 分支、倒计时、按钮禁用
  const src = readFileSync(new URL('../src/components/InspirationDetailPage.tsx', import.meta.url), 'utf8');
  ok(/Number\(\(e as any\)\?\.status\) === 429/.test(src), '必须按 status 识别 429');
  ok(/recheckRetrySeconds\(e as any\) \?\? 60/.test(src) && /setRetryLeft\(sec\)/.test(src), '必须读秒数并进入倒计时');
  ok(/disabled=\{rechecking \|\| retryLeft > 0\}/.test(src), '检查中与倒计时期间按钮禁用');
  ok(/setTimeout\(\(\) => setRetryLeft\(s => Math\.max\(0, s - 1\)\), 1000\)/.test(src), '每秒倒计时');
  ok(/RECHECK_FAILED_TEXT/.test(src), '网络 / 500 显示「检查失败，请重试」');
  // api 层：POST + 读 Retry-After 头
  const api = readFileSync(new URL('../src/lib/api.ts', import.meta.url), 'utf8');
  ok(/originality\/recheck`,\s*\{ method: 'POST'/.test(api), '必须 POST /originality/recheck');
  ok(/res\.headers\.get\('Retry-After'\)/.test(api), '必须读 Retry-After 头');
});

test('R11：unknown 抽屉原样显示 error 并补一句白话', () => {
  ok(RECHECK_UNKNOWN_HINT.includes('检索结果不足') && RECHECK_UNKNOWN_HINT.includes('重新检查'), RECHECK_UNKNOWN_HINT);
  const src = readFileSync(new URL('../src/components/InspirationDetailPage.tsx', import.meta.url), 'utf8');
  // W337：unknown 仍是「失败原因」红色；其它状态改叫「检查诊断」中性小字
  ok(/parseCheckDiagnosis\(oDetail\.error/.test(src), 'error 走统一诊断口径');
  ok(/diag\.tone === 'error'/.test(src), '只有失败态用红字');
  ok(/originalityStatus === 'unknown' && \(/.test(src) && /\{RECHECK_UNKNOWN_HINT\}/.test(src), 'unknown 补白话解释');
});

// ================= W291 R12 重查超时兜底 =================

const RECHECK_TIMEOUT_TEXT = '检查超时，可能仍在后台运行，稍后可刷新查看结果';
const RECHECK_TIMEOUT_MS = 150000;

test('R12：重查 150 秒超时——提示不说「失败」、不自动重试', () => {
  ok(RECHECK_TIMEOUT_TEXT.includes('超时') && RECHECK_TIMEOUT_TEXT.includes('后台运行'), RECHECK_TIMEOUT_TEXT);
  ok(!RECHECK_TIMEOUT_TEXT.includes('失败'), '超时不能说「失败」：后端可能真的跑完并落库了');
  strictEqual(RECHECK_TIMEOUT_MS, 150000, '必须是 150 秒，不是 120');
  const api = readFileSync(new URL('../src/lib/api.ts', import.meta.url), 'utf8');
  ok(/export const RECHECK_TIMEOUT_MS = 150_000;/.test(api), 'api 层 150 秒常量');
  ok(/const ctl = new AbortController\(\)/.test(api) && /signal: ctl\.signal/.test(api), '必须用 AbortController');
  ok(/setTimeout\(\(\) => \{ timedOut = true; ctl\.abort\(\); \}, opts\.timeoutMs \?\? RECHECK_TIMEOUT_MS\)/.test(api), '到点 abort');
  ok(/err\.timeout = true/.test(api) && /err\.aborted = true/.test(api), '超时与取消要分得清');
  ok(/if \(opts\.signal\?\.aborted\)/.test(api), '外部取消要识别');
  const src = readFileSync(new URL('../src/components/InspirationDetailPage.tsx', import.meta.url), 'utf8');
  const s = src.indexOf('const doRecheck');
  const block = src.slice(s, src.indexOf('/* -------- 一键创建', s));
  ok(/\(e as any\)\?\.timeout/.test(block) && /setRecheckMsg\(\{ kind: 'warn', text: RECHECK_TIMEOUT_TEXT \}\)/.test(block), '超时走 warn 提示，不是失败');
  // 不自动重试：doRecheck 里只发一次重查请求，也没有再调自己
  strictEqual((block.match(/api\.inspirationRecheck\(/g) || []).length, 1, '不得自动重试');
  ok(!/doRecheck\(/.test(block), 'doRecheck 不得递归调用自己');
});

test('R12：卸载 / 路由离开时取消在途请求，之后不再 setState', () => {
  const src = readFileSync(new URL('../src/components/InspirationDetailPage.tsx', import.meta.url), 'utf8');
  ok(/const recheckAbortRef = useRef<AbortController \| null>\(null\)/.test(src), '必须有 AbortController ref');
  ok(/return \(\) => \{ mountedRef\.current = false; recheckAbortRef\.current\?\.abort\(\); \};/.test(src), '卸载 / 换 id 时 abort');
  ok(/mountedRef\.current = true;/.test(src), '挂载时恢复标记');
  ok(/api\.inspirationRecheck\(id, \{ signal: ctl\.signal \}\)/.test(src), '请求必须带上取消信号');
  ok(/if \(\(e as any\)\?\.aborted \|\| !mountedRef\.current\) return;/.test(src), '取消后静默返回');
  ok((src.match(/if \(!mountedRef\.current\) return;/g) || []).length >= 2, '成功路径也要防卸载后 setState');
  ok(/if \(mountedRef\.current\) setRechecking\(false\);/.test(src), 'finally 里也要防卸载');
});

// ================= W293 R13 「通过」语义修正 =================

test('R13：五种徽标的文案与颜色两两不同；passed 不是「通过」、不用绿色', () => {
  const statuses = ['blocked', 'review', 'unknown', 'unchecked', 'passed'];
  const metas = statuses.map(originalityMeta);
  strictEqual(new Set(metas.map(m => m.label)).size, 5, '五种文案必须互不相同');
  const colors = metas.map(m => { const s = toneChipStyle(m.tone); return `${s.background}|${s.color}|${s.ring || ''}`; });
  strictEqual(new Set(colors).size, 5, `五种颜色必须互不相同：${colors.join(' / ')}`);
  // passed：不是「通过 / 安全 / 原创」，不用绿色
  const passed = originalityMeta('passed');
  strictEqual(passed.label, '已查·未发现重合');
  ok(!['通过', '安全', '原创'].some(w => passed.label.includes(w)), passed.label);
  const ps = toneChipStyle(passed.tone);
  ok(!ps.background.includes('success') && !ps.color.includes('success'), 'passed 不得用绿色');
  ok(/--ink-(400|500|600)/.test(ps.background) && ps.color.includes('--ink-700'), 'passed 用中性灰蓝');
  // 语义层：drama.ts 里 passed 确实指向 neutral，unchecked 指向 idle
  const lib = readFileSync(new URL('../src/lib/drama.ts', import.meta.url), 'utf8');
  ok(/passed: \{ label: '已查·未发现重合', tone: 'neutral' \}/.test(lib), 'drama.ts passed → 未发现重合 / neutral');
  ok(/unchecked: \{ label: '未检查', tone: 'idle' \}/.test(lib), 'drama.ts unchecked → idle');
  ok(/export const PASSED_TOOLTIP = '机器仅在检索结果中比对，未发现重合不代表内容原创；正式使用前建议人工确认。';/.test(lib), 'tooltip 文案');
});

test('R13：passed 徽标有 tooltip；抽屉有覆盖范围说明', () => {
  ok(PASSED_TOOLTIP.includes('未发现重合不代表内容原创') && PASSED_TOOLTIP.includes('人工确认'), PASSED_TOOLTIP);
  for (const f of ['../src/components/InspirationPage.tsx', '../src/components/InspirationDetailPage.tsx']) {
    const src = readFileSync(new URL(f, import.meta.url), 'utf8');
    ok(/PASSED_TOOLTIP/.test(src), `${f} 必须用 PASSED_TOOLTIP`);
    ok(/group-hover:block/.test(src) && /role="tooltip"/.test(src), `${f} 必须有可展开的 tooltip`);
    ok(/const isPassed = /.test(src), `${f} 必须按 passed 判定`);
  }
  // 覆盖范围说明：给得出就说，给不出就写「未提供」，不编造
  const d = parseOriginalityDetail({ queries: ['a', 'b', 'c'], hits: [{ url: 'u1' }, { url: 'u2' }], evidence_basis: { fulltext: 30, snippet: 23 } });
  const text = originalityCoverage(d);
  ok(text.includes('检索 3 次') && text.includes('比对 2 个 URL') && text.includes('判定依据：正文 30 篇 · 摘要 23 条'), text);
  ok(text.includes('未覆盖：检索库之外的内容'), text);
  const none = originalityCoverage(parseOriginalityDetail({ queries: [], hits: [] }));
  ok(none.includes('判定依据：未提供'), none);
  const detailSrc = readFileSync(new URL('../src/components/InspirationDetailPage.tsx', import.meta.url), 'utf8');
  ok(/\{originalityCoverage\(oDetail\)\}/.test(detailSrc), '抽屉必须渲染覆盖范围说明');
  // 口径统一：抽屉的「判定」不再直接甩 passed 枚举
  ok(/判定：\{originalityMeta\(oDetail\.status \|\| originalityStatus\)\.label\}/.test(detailSrc), '判定要显示中文标签');
  // 全仓：灵感相关文案里不再把 passed 说成「通过」
  for (const f of ['../src/components/InspirationPage.tsx', '../src/components/InspirationDetailPage.tsx', '../src/lib/inspiration.ts']) {
    const src = readFileSync(new URL(f, import.meta.url), 'utf8');
    ok(!/['「]通过['」]/.test(src), `${f} 不得再出现「通过」文案`);
  }
});

// ================= W296 R14 机器通过需人工确认 =================

test('R14：确认区显示条件只认 needs_human_confirm；两种来源两套文案', () => {
  strictEqual(needsHumanConfirm({ needs_human_confirm: true }), true);
  for (const v of [false, undefined, null, 'true', 1, 0]) strictEqual(needsHumanConfirm({ needs_human_confirm: v }), false, String(v));
  // 两种来源
  strictEqual(confirmKindOf('review'), 'review');
  strictEqual(confirmKindOf('passed'), 'machine_passed');
  strictEqual(confirmKindOf('blocked'), 'machine_passed');
  ok(MACHINE_PASSED_CONFIRM_TITLE.includes('不等于确认原创') && MACHINE_PASSED_CONFIRM_TITLE.includes('人工确认'), MACHINE_PASSED_CONFIRM_TITLE);
  ok(MACHINE_PASSED_CONFIRM_TITLE !== '该条目被判为需人工确认原创风险', '两套文案必须能区分');
  // 源码层
  const src = readFileSync(new URL('../src/components/InspirationDetailPage.tsx', import.meta.url), 'utf8');
  ok(/const needConfirm = needsHumanConfirm\(d as any\) \|\| confirmRequired;/.test(src), '显示条件必须是 needs_human_confirm（或 409 兜底标记）');
  ok(!/showsReviewConfirm/.test(src), '不得再用 status === review 的本地判断');
  ok(/const confirmKind = confirmKindOf\(originalityStatus\)/.test(src), '文案来源按状态分两套');
  ok(/confirmKind === 'review' \? REVIEW_CONFIRM_TITLE : MACHINE_PASSED_CONFIRM_TITLE/.test(src), '标题分两套');
  ok(/confirmKind === 'review' \? REVIEW_CONFIRM_DESC : MACHINE_PASSED_CONFIRM_DESC/.test(src), '说明分两套');
  const lib = readFileSync(new URL('../src/lib/drama.ts', import.meta.url), 'utf8');
  ok(!/export function showsReviewConfirm/.test(lib), '旧的本地判断函数应删除');
});

test('R14：409 ITEM_ORIGINALITY_CONFIRM_REQUIRED → 就地展开确认区 + 红条显示真实 code', () => {
  const parsed = parseOriginalityError({
    detail: { detail: '机器未发现重合，但按产品口径仍需人工确认一次才能建项目', code: 'ITEM_ORIGINALITY_CONFIRM_REQUIRED',
              originality_status: 'passed', needs_human_confirm: true },
  });
  strictEqual(parsed.blocked, true, '红条要能显示这个 code');
  strictEqual(parsed.code, CONFIRM_REQUIRED_CODE);
  strictEqual(shouldSyncAfterGate(CONFIRM_REQUIRED_CODE), false, '这个 code 不改库里的状态，不同步');
  strictEqual(CONFIRM_REQUIRED_HINT, '请确认后再创建');
  const src = readFileSync(new URL('../src/components/InspirationDetailPage.tsx', import.meta.url), 'utf8');
  const s = src.indexOf('if (parsed.code === CONFIRM_REQUIRED_CODE)');
  const block = src.slice(s, src.indexOf('if (parsed.blocked)', s));
  ok(s > 0, '必须有新 code 的分支');
  ok(/setConfirmRequired\(true\)/.test(block) && /setForceTarget\(target\)/.test(block), '必须就地展开确认区');
  ok(/setGateError\(\{ kind: 'originality', code: parsed\.code, reason: parsed\.reason \}\)/.test(block), '红条仍显示真实 code');
  ok(/\{confirmRequired && \(/.test(src) && /\{CONFIRM_REQUIRED_HINT\}/.test(src), '确认区里补一句「请确认后再创建」');
  ok(/setConfirmRequired\(false\)/.test(src), '取消与成功要清掉兜底标记');
});

test('R14：evidence_basis 两种显示（有值 / null）', () => {
  const withBasis = parseOriginalityDetail({ evidence_basis: { fulltext: 30, snippet: 23 } });
  deepStrictEqual(withBasis.evidenceBasis, { fulltext: 30, snippet: 23 });
  ok(originalityCoverage(withBasis).includes('判定依据：正文 30 篇 · 摘要 23 条'));
  strictEqual(parseOriginalityDetail({ evidence_basis: null }).evidenceBasis, null);
  strictEqual(parseOriginalityDetail({}).evidenceBasis, null);
  ok(originalityCoverage(parseOriginalityDetail({})).includes('判定依据：未提供'));
  // 非法值不炸、归零
  deepStrictEqual(parseOriginalityDetail({ evidence_basis: { fulltext: 'x', snippet: -3 } }).evidenceBasis, { fulltext: 0, snippet: 0 });
});

// ================= W297 R15 确认区等宽 + 展开时不推动其它按钮 =================

// --- mirror of lib/drama.ts confirmActionClass / CONFIRM_ACTIONS_ROW_CLASS ---
const CONFIRM_ACTIONS_ROW_CLASS = 'grid grid-cols-[repeat(auto-fit,minmax(112px,1fr))] gap-2';
function confirmActionClass(kind) {
  return `${kind === 'submit' ? 'btn-primary' : 'btn-ghost'} !py-1.5 !px-3 text-[12px] w-full`;
}

test('R15：确认区两个按钮尺寸类逐个相同（等宽等高），只有颜色层不同', () => {
  const submit = confirmActionClass('submit');
  const cancel = confirmActionClass('cancel');
  const sizeOf = s => s.split(' ').filter(c => !/^btn-(primary|ghost)$/.test(c)).join(' ');
  strictEqual(sizeOf(submit), sizeOf(cancel), `尺寸类必须相同：${submit} / ${cancel}`);
  ok(submit.includes('btn-primary') && cancel.includes('btn-ghost'), '颜色层不同：主按钮 / 次按钮');
  ok(submit.includes('w-full') && cancel.includes('w-full'), '两个都要 w-full 撑满各自的栅格轨道');
  ok(!/flex-1/.test(submit + cancel), '不用 flex-1（百分比 basis 会被内容算歪）');
  ok(/grid-cols-\[repeat\(auto-fit,minmax\(112px,1fr\)\)\]/.test(CONFIRM_ACTIONS_ROW_CLASS), '按钮行是等宽自适应栅格');
  // 源码层：确认区必须走这两个导出，不能再写死类名
  const src = readFileSync(new URL('../src/components/InspirationDetailPage.tsx', import.meta.url), 'utf8');
  const lib = readFileSync(new URL('../src/lib/drama.ts', import.meta.url), 'utf8');
  ok(/export function confirmActionClass\(kind: 'submit' \| 'cancel'\)/.test(lib), 'lib 里要有同源实现');
  ok(/export const CONFIRM_ACTIONS_ROW_CLASS = 'grid grid-cols-\[repeat\(auto-fit,minmax\(112px,1fr\)\)\] gap-2'/.test(lib), 'lib 里要有按钮行类名');
  const s = src.indexOf('const renderConfirmArea');
  const block = src.slice(s, src.indexOf('const onCreateClick', s));
  ok(s > 0 && block.includes("className={confirmActionClass('submit')}") && block.includes("className={confirmActionClass('cancel')}"), '两个按钮都走 confirmActionClass');
  ok(block.includes('className={CONFIRM_ACTIONS_ROW_CLASS}'), '按钮行用等宽栅格类');
  ok(!/flex-1/.test(block), '确认区里不得再有 flex-1');
  ok(!/autoFocus/.test(block), '确认区不得用 autoFocus（移动端会先聚焦页面内那份并把页面滚走）');
});

test('R15：确认区展开时次级操作收起、红条与确认区在面板末尾、吸底栏确认区在按钮行之前', () => {
  const src = readFileSync(new URL('../src/components/InspirationDetailPage.tsx', import.meta.url), 'utf8');
  // 桌面面板顺序：创建 → 次级（仅 !confirmOpen）→ 红条 → 确认区
  const p = src.indexOf('<div className="text-[12.5px] font-semibold text-white mb-1">操作</div>');
  const panel = src.slice(p, src.indexOf('{/* 评分卡', p));
  ok(p > 0, '要找到操作面板');
  const iCreate = panel.indexOf('{createActions}');
  const iSecondary = panel.indexOf('{!confirmOpen && (');
  const iRed = panel.indexOf('{gateErrorBar}');
  const iArea = panel.indexOf('{renderConfirmArea(desktopAreaRef, desktopReasonRef)}');
  ok(iCreate >= 0 && iCreate < iSecondary && iSecondary < iRed && iRed < iArea,
    `顺序应为 创建 < 次级 < 红条 < 确认区（${iCreate}/${iSecondary}/${iRed}/${iArea}）`);
  // 次级三个按钮都在 !confirmOpen 里
  const sec = panel.slice(iSecondary, iRed);
  for (const t of ['>编辑</button>', '>重新生成</button>', '>淘汰</button>']) ok(sec.includes(t), `次级按钮 ${t} 必须在 !confirmOpen 里`);
  ok(/className="btn-ghost w-full" onClick=\{\(\) => setEditing\(true\)\}/.test(sec), '「编辑」保持 ghost');
  // 吸底栏顺序：红条 → 确认区 → 按钮行（按钮行贴底不动）
  const m = src.indexOf('移动端：操作按钮吸底');
  const bar = src.slice(m, src.indexOf('{/* 编辑弹窗 */}', m));
  const bRed = bar.indexOf('{gateErrorBar}');
  const bArea = bar.indexOf('{renderConfirmArea(null, stickyReasonRef)}');
  const bRow = bar.indexOf('{createActionsCompact}');
  ok(m > 0 && bRed >= 0 && bRed < bArea && bArea < bRow,
    `吸底栏顺序应为 红条 < 确认区 < 按钮行（${bRed}/${bArea}/${bRow}）`);
  // 焦点：只在「收起 → 展开」时给可见那一份
  ok(/if \(!forceTarget \|\| prev\) return;/.test(src), '切换目标时不抢焦点');
  ok(/stickyReasonRef\.current\?\.focus\(\{ preventScroll: true \}\)/.test(src), '移动端聚焦吸底那份且不滚页面');
  ok(/desktopAreaRef\.current\?\.lastElementChild\?\.scrollIntoView\(\{ block: 'nearest' \}\)/.test(src), '桌面端只保证两个按钮可见（按钮行已在视口内就不滚）');
});

test('R15：详情页的 hooks 全部在早退之前（每次渲染钩子数量必须一致，否则 React #310）', () => {
  const src = readFileSync(new URL('../src/components/InspirationDetailPage.tsx', import.meta.url), 'utf8');
  const s = src.indexOf('export default function InspirationDetailPage');
  const body = src.slice(s + 1);
  const m = /^function /m.exec(body);   // 下一个顶层组件（EditInspirationDialog）之前就是本组件
  const comp = m ? body.slice(0, m.index) : body;
  const early = comp.indexOf('if (loading) {');
  ok(s > 0 && early > 0, '要找到早退分支');
  const tail = comp.slice(early);
  for (const h of ['useState(', 'useRef(', 'useEffect(', 'useCallback(', 'useMemo(', 'useLayoutEffect(']) {
    ok(!tail.includes(h), `早退之后不得再出现 ${h}`);
  }
});

// ================= W299 R16 固定定位根因 + 徽标对比度 + 确认区文案带类型 =================

test('R16：入场动画结束后不残留 transform（填充模式 backwards，不能 both / forwards）', () => {
  // 注释里的字样不算数：先去掉 CSS 注释再查
  const css = readFileSync(new URL('../src/app/globals.css', import.meta.url), 'utf8').replace(/\/\*[\s\S]*?\*\//g, '');
  const i = css.indexOf('@keyframes fade-in-up');
  ok(i > 0, '要找到 @keyframes fade-in-up');
  const block = css.slice(i, css.indexOf('}', css.indexOf('}', i) + 1) + 1);   // from / to 两条
  ok(/from\s*\{[^}]*transform:\s*translateY\(10px\)/.test(block), '起始帧保持上移入场');
  // 真正生效的是填充模式：动画插值过 transform 之后，Chromium 把 forwards 填充值算成 matrix(1,0,0,1,0,0)，
  // 结束帧写 transform: none 也一样（浏览器实测），所以不能靠结束帧
  const rule = /\.animate-fade-in\s*\{([^}]*)\}/.exec(css);
  ok(rule, '要找到 .animate-fade-in 规则');
  ok(/animation:\s*fade-in-up/.test(rule[1]), '仍然用 fade-in-up');
  ok(/\bbackwards\b/.test(rule[1]), `填充模式必须是 backwards：${rule[1].trim()}`);
  ok(!/\b(both|forwards)\b/.test(rule[1]), '不得用 both / forwards（动画结束后会残留 transform）');
  // <main> 仍然挂这个类（根因就出在它身上）
  const shell = readFileSync(new URL('../src/app/page.tsx', import.meta.url), 'utf8');
  ok(/<main[\s\S]{0,160}?animate-fade-in/.test(shell), '<main> 仍带 animate-fade-in');
  // 详情页吸底栏回到 main 里（不再靠 portal 绕开）
  const detail = readFileSync(new URL('../src/components/InspirationDetailPage.tsx', import.meta.url), 'utf8');
  ok(!/const overlay = /.test(detail), '不再需要 overlay portal');
  ok(/<div className="fixed bottom-0 inset-x-0 z-40 lg:hidden"/.test(detail), '吸底栏留在 main 里');
});

// --- 颜色工具：从 globals.css 读真实 token，算渲染色 / 对比度 / ΔE ---
const CSS_VARS = (() => {
  const css = readFileSync(new URL('../src/app/globals.css', import.meta.url), 'utf8');
  const out = {};
  for (const m of css.matchAll(/--([a-z0-9-]+):\s*(\d+),\s*(\d+),\s*(\d+)\s*;/g)) out[m[1]] = [Number(m[2]), Number(m[3]), Number(m[4])];
  return out;
})();
function parseColor(s) {
  if (s === 'transparent') return [0, 0, 0, 0];
  let m = /^rgba\(var\(--([a-z0-9-]+)\),([\d.]+)\)$/.exec(s);
  if (m) return [...CSS_VARS[m[1]], Number(m[2])];
  m = /^rgb\(var\(--([a-z0-9-]+)\)\)$/.exec(s);
  if (m) return [...CSS_VARS[m[1]], 1];
  throw new Error(`无法解析颜色：${s}`);
}
function over(fg, bg) { const a = fg[3]; return [0, 1, 2].map(i => Math.round(fg[i] * a + bg[i] * (1 - a))); }
function relLum([r, g, b]) {
  const f = v => { const x = v / 255; return x <= 0.03928 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4; };
  return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
}
function contrast(a, b) { const la = relLum(a), lb = relLum(b); return (Math.max(la, lb) + 0.05) / (Math.min(la, lb) + 0.05); }
function toLab([r, g, b]) {
  const f = v => { const x = v / 255; return x <= 0.04045 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4; };
  const [R, G, B] = [f(r), f(g), f(b)];
  const X = (0.4124 * R + 0.3576 * G + 0.1805 * B) / 0.95047, Y = 0.2126 * R + 0.7152 * G + 0.0722 * B, Z = (0.0193 * R + 0.1192 * G + 0.9505 * B) / 1.08883;
  const g2 = t => (t > 0.008856 ? t ** (1 / 3) : 7.787 * t + 16 / 116);
  const [fx, fy, fz] = [g2(X), g2(Y), g2(Z)];
  return [116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz)];
}
function deltaE(a, b) { const la = toLab(a), lb = toLab(b); return Math.sqrt(la.reduce((s, v, i) => s + (v - lb[i]) ** 2, 0)); }
const fmt = c => `rgb(${c.join(', ')})`;

test('R16：五种徽标文字对比度 ≥ 4.5:1；「未发现重合」与「未检查」底色 ΔE ≥ 8', (t) => {
  // 徽标真实出现的三种底色：详情页（页面底）、列表卡片（glass-panel）、列表悬停行（ink-200 40% 叠在卡片上）
  const c0 = CSS_VARS['ink-0'], c1 = CSS_VARS['ink-100'], c2 = CSS_VARS['ink-200'];
  ok(c0 && c1 && c2, '要能从 globals.css 读到 --ink-0 / --ink-100 / --ink-200');
  const bgs = { 页面底: c0, 卡片底: c1, 悬停行: c0.map((_, i) => Math.round(c1[i] * 0.6 + c2[i] * 0.4)) };
  const statuses = ['blocked', 'review', 'passed', 'unknown', 'unchecked'];
  const rendered = {};
  const lines = [];
  for (const st of statuses) {
    const s = toneChipStyle(originalityMeta(st).tone);
    const fg = parseColor(s.color).slice(0, 3);
    const fill = parseColor(s.background);
    rendered[st] = {};
    for (const [name, bg] of Object.entries(bgs)) {
      const r = over(fill, bg);
      rendered[st][name] = r;
      const c = contrast(fg, r);
      ok(c >= 4.5, `${st} 在${name}上文字对比度 ${c.toFixed(2)}:1 < 4.5:1（文字 ${fmt(fg)} / 底 ${fmt(r)}）`);
      lines.push(`${st.padEnd(9)} ${name}  底 ${fmt(r).padEnd(18)} 文字 ${fmt(fg).padEnd(18)} 对比度 ${c.toFixed(2)}:1`);
    }
  }
  // 「未检查」：描边、无底色、亮一档灰字
  const idle = toneChipStyle('idle');
  strictEqual(idle.background, 'transparent');
  ok(/inset 0 0 0 1px/.test(idle.ring || ''), '未检查用内描边（不占尺寸）');
  ok(idle.color.includes('--ink-600'), '未检查文字提到 ink-600');
  // 描边与文字的非文本对比度 ≥ 3:1（WCAG 1.4.11）
  const ring = parseColor(/rgb\(var\(--[a-z0-9-]+\)\)/.exec(idle.ring)[0]).slice(0, 3);
  for (const [name, bg] of Object.entries(bgs)) ok(contrast(ring, bg) >= 3, `未检查描边在${name}上对比度 ${contrast(ring, bg).toFixed(2)} < 3`);
  // ΔE：未发现重合 vs 未检查（两种底色上都要 ≥ 8）
  const pairs = [];
  for (let i = 0; i < statuses.length; i++) for (let j = i + 1; j < statuses.length; j++) {
    for (const name of Object.keys(bgs)) {
      const d = deltaE(rendered[statuses[i]][name], rendered[statuses[j]][name]);
      pairs.push({ a: statuses[i], b: statuses[j], name, d });
    }
  }
  for (const name of Object.keys(bgs)) {
    const d = pairs.find(p => p.a === 'passed' && p.b === 'unchecked' && p.name === name).d;
    ok(d >= 8, `未发现重合 vs 未检查 在${name}上 ΔE ${d.toFixed(1)} < 8`);
  }
  lines.push('两两底色 ΔE（页面底 / 卡片底）：');
  for (let i = 0; i < statuses.length; i++) for (let j = i + 1; j < statuses.length; j++) {
    const dp = pairs.find(p => p.a === statuses[i] && p.b === statuses[j] && p.name === '页面底').d;
    const dc = pairs.find(p => p.a === statuses[i] && p.b === statuses[j] && p.name === '卡片底').d;
    lines.push(`  ${statuses[i].padEnd(9)} vs ${statuses[j].padEnd(9)} ${dp.toFixed(1).padStart(5)} / ${dc.toFixed(1).padStart(5)}`);
  }
  t.diagnostic('\n' + lines.join('\n'));
  // 源码层：两页都用 originalityChipStyle（唯一映射）
  for (const f of ['../src/components/InspirationPage.tsx', '../src/components/InspirationDetailPage.tsx']) {
    const src = readFileSync(new URL(f, import.meta.url), 'utf8');
    ok(/originalityChipStyle\(/.test(src) && /style=\{(oStyle|st)\}/.test(src), `${f} 徽标必须走 originalityChipStyle`);
  }
});

// --- mirror of lib/drama.ts confirmSubmitText / confirmTargetHint ---
function confirmSubmitText(target, busy) {
  if (busy) return '创建中…';
  return target === 'novel' ? '确认并创建小说' : '确认并创建漫剧';
}
function confirmTargetHint(target) { return target === 'novel' ? '将创建：小说项目' : '将创建：漫剧草稿'; }

test('R16：确认区提交按钮文案与「将创建」小字随目标类型切换；两按钮仍等宽', () => {
  strictEqual(confirmSubmitText('novel', false), '确认并创建小说');
  strictEqual(confirmSubmitText('drama', false), '确认并创建漫剧');
  strictEqual(confirmSubmitText('novel', true), '创建中…');
  strictEqual(confirmSubmitText('drama', true), '创建中…');
  strictEqual(confirmTargetHint('novel'), '将创建：小说项目');
  strictEqual(confirmTargetHint('drama'), '将创建：漫剧草稿');
  // 两种文案等长 → 切换类型不改变按钮宽度
  strictEqual(confirmSubmitText('novel', false).length, confirmSubmitText('drama', false).length);
  const src = readFileSync(new URL('../src/components/InspirationDetailPage.tsx', import.meta.url), 'utf8');
  ok(/\{confirmSubmitText\(forceTarget, !!createBusy\)\}/.test(src), '提交按钮文案必须走 confirmSubmitText');
  ok(/\{confirmTargetHint\(forceTarget\)\}/.test(src), '标题下方必须有一行「将创建：…」');
  const lib = readFileSync(new URL('../src/lib/drama.ts', import.meta.url), 'utf8');
  ok(/export function confirmSubmitText\(target: 'novel' \| 'drama', busy: boolean\)/.test(lib), 'lib 里要有同源实现');
  ok(/export function confirmTargetHint\(target: 'novel' \| 'drama'\)/.test(lib), 'lib 里要有同源实现');
  // 等宽：两个按钮仍走 confirmActionClass（w-full），行是 auto-fit 等宽栅格
  ok(/className=\{confirmActionClass\('submit'\)\}/.test(src) && /className=\{confirmActionClass\('cancel'\)\}/.test(src), '两个按钮仍走 confirmActionClass');
  ok(/minmax\(112px,1fr\)/.test(CONFIRM_ACTIONS_ROW_CLASS), '窄栏放不下两列时上下排列，仍等宽');
});



// ================= W337 R21：候选作品 / 同名信号 / 检查诊断 =================
// 镜像（与 lib/drama.ts 同源）
const NO_ELEMENT_EVIDENCE_TEXT = '无要素证据';
const NO_ELEMENT_EVIDENCE_HINT = '检索到了这条候选，但没有逐字重合证据支持';
const CANDIDATES_HEADING = '检索到的候选作品';
const OUR_ELEMENTS_HEADING = '我方要素（判定依据）';
const CHECK_DIAGNOSIS_HEADING = '检查诊断';
const HIT_ELEMENT_LABEL = {
  E1: '身份/主角设定', E3: '核心冲突', E4: '世界规则/金手指', E5: '关键道具', E6: '独特组合',
};
function hitElementLabel(code) {
  const raw = String(code ?? '').trim();
  return HIT_ELEMENT_LABEL[raw.toUpperCase()] || ORIGINALITY_ELEMENT_LABEL[raw] || raw;
}
const HIT_RISK_LABEL = { low: '未发现实质重合', medium: '需人工确认', high: '有实质性重合' };
function hitRiskLabel(risk) {
  const key = String(risk ?? '').trim().toLowerCase();
  if (!key) return '未提供';
  return HIT_RISK_LABEL[key] || String(risk).trim();
}
function parseOriginalityHit(hit) {
  const raw = (hit && typeof hit === 'object') ? hit : {};
  const matched = Array.isArray(raw.matched_elements) ? raw.matched_elements.map(hitElementLabel).filter(Boolean) : [];
  const evidence = Array.isArray(raw.evidence)
    ? raw.evidence.filter(e => e && typeof e === 'object')
      .map(e => ({ label: hitElementLabel(e.element), quote: String(e.quote ?? '').trim() }))
      .filter(e => !!e.quote)
    : [];
  const kind = String(raw.collision_kind ?? '').trim();
  return {
    title: String(raw.title ?? raw.name ?? '').trim() || '（无标题）',
    platform: String(raw.platform ?? raw.source ?? '').trim() || '—',
    url: typeof raw.url === 'string' ? raw.url : '',
    riskLabel: hitRiskLabel(raw.risk),
    matchedElements: matched,
    elementEvidence: evidence,
    legacyQuotes: {
      our: typeof raw.our_quote === 'string' ? raw.our_quote : '',
      their: typeof raw.their_quote === 'string' ? raw.their_quote : '',
      quote: typeof raw.quote === 'string' ? raw.quote : '',
    },
    hasElementEvidence: matched.length > 0 || evidence.length > 0,
    titleCollision: raw.title_collision === true || kind !== '',
    collisionTitle: String(raw.collision_title ?? '').trim(),
    collisionKind: kind,
  };
}
function summarizeHits(hits) {
  const arr = Array.isArray(hits) ? hits : [];
  const views = arr.map(parseOriginalityHit);
  return { views, total: views.length, withEvidence: views.filter(v => v.hasElementEvidence).length,
           collisions: views.filter(v => v.titleCollision) };
}
const COLLISION_PREVIEW = 3;
function collisionSummaryText(view) {
  const n = view.collisions.length;
  if (!n) return '';
  const shown = view.collisions.slice(0, COLLISION_PREVIEW)
    .map(c => `${c.collisionTitle || c.title}（${c.platform}）`).join('、');
  return `检测到 ${n} 条同名作品：${shown}${n > COLLISION_PREVIEW ? ` 等 ${n} 条` : ''}`;
}
function parseCheckDiagnosis(raw, status) {
  const text = String(raw ?? '').trim();
  const failed = String(status ?? '').trim() === 'unknown';
  if (!text) return { heading: failed ? '失败原因' : '检查诊断', tone: failed ? 'error' : 'neutral', text: '' };
  if (failed) return { heading: '失败原因', tone: 'error', text };
  const parts = []; let rest = text;
  const take = (re, render) => { const m = rest.match(re); if (!m) return; parts.push(render(m)); rest = rest.replace(m[0], ' '); };
  take(/title_collision:([^\s;；，,]+)/, m => {
    const p = String(m[1] || '').split('/').filter(Boolean).join(' / ');
    return p ? `检测到同名作品（平台：${p}）` : '检测到同名作品';
  });
  take(/evidence=fulltext:(\d+)\/snippet:(\d+)/, m => `证据构成：正文 ${m[1]} 篇 / 摘要 ${m[2]} 条`);
  take(/insufficient_candidates:(\d+)\/(\d+)/, m => `候选不足：可用 ${m[1]} / 共 ${m[2]} 条`);
  take(/zero_result_queries=(\d+)\/(\d+)/, m => `无结果的检索式 ${m[1]}/${m[2]} 条`);
  if (/judge_inconsistent/.test(rest)) { parts.push('两次判定结果不一致'); rest = rest.replace(/judge_inconsistent/g, ' '); }
  const leftover = rest.replace(/[;；,，]+/g, ' ').replace(/\s+/g, ' ').trim();
  if (leftover) parts.push(leftover);
  return { heading: '检查诊断', tone: 'neutral', text: parts.join('；') };
}

const HITS_FIXTURE = [
  // 1 同名作品 + 要素证据
  { url: 'https://example.com/a', title: '剑骨焚天', platform: '懒人听书', risk: 'low',
    matched_elements: ['E1', 'E3'], evidence: [{ element: 'E1', quote: '少年以剑骨为祭' }],
    title_collision: true, collision_kind: 'exact', collision_title: '剑骨焚天' },
  // 2 无任何要素证据
  { url: 'https://example.com/b', title: '万古焚天', platform: '喜马拉雅', risk: 'low', matched_elements: [], evidence: [] },
  // 3 medium + 历史 quote 形态
  { url: 'https://example.com/c', title: '旧证据行', platform: '起点', risk: 'medium', our_quote: '剑骨为祭', their_quote: '以骨铸剑' },
];

test('W337：候选卡片给各自的机器判定（low/medium/high → 中文），未知原样', () => {
  strictEqual(hitRiskLabel('low'), '未发现实质重合');
  strictEqual(hitRiskLabel('medium'), '需人工确认');
  strictEqual(hitRiskLabel('high'), '有实质性重合');
  strictEqual(hitRiskLabel(''), '未提供');
  strictEqual(hitRiskLabel('weird'), 'weird', '未知值原样显示，不猜');
  const v = summarizeHits(HITS_FIXTURE);
  strictEqual(v.views[0].riskLabel, '未发现实质重合');
  strictEqual(v.views[2].riskLabel, '需人工确认');
});

test('W337：有要素证据 → 列出要素中文标签 + 对应 quote；只有 matched 无 quote 也要标出来', () => {
  const v = summarizeHits(HITS_FIXTURE);
  strictEqual(v.views[0].elementEvidence[0].label, '身份/主角设定');
  strictEqual(v.views[0].elementEvidence[0].quote, '少年以剑骨为祭');
  strictEqual(v.views[0].matchedElements.join('、'), '身份/主角设定、核心冲突');
  strictEqual(v.views[0].hasElementEvidence, true);
  // matched_elements 有、evidence 为空 → 仍算「有要素证据」，但界面写「（无引文）」
  const onlyMatched = parseOriginalityHit({ matched_elements: ['E4'], evidence: [] });
  strictEqual(onlyMatched.elementEvidence.length, 0);
  strictEqual(onlyMatched.hasElementEvidence, true);
  // 都没有 → 无要素证据
  const none = parseOriginalityHit({ title: 'x' });
  strictEqual(none.hasElementEvidence, false);
  strictEqual(none.elementEvidence.length, 0);
  strictEqual(NO_ELEMENT_EVIDENCE_TEXT, '无要素证据');
});

test('W337：同名作品要醒目（warn 黄），字段缺失时不渲染、不报错', () => {
  const v = summarizeHits(HITS_FIXTURE);
  strictEqual(v.collisions.length, 1);
  strictEqual(v.collisions[0].collisionTitle, '剑骨焚天');
  strictEqual(collisionSummaryText(v), '检测到 1 条同名作品：剑骨焚天（懒人听书）');
  // 字段不存在 → 不算同名
  const plain = parseOriginalityHit({ title: 'x', platform: 'p' });
  strictEqual(plain.titleCollision, false);
  // 老证据只有 collision_kind → 也认
  strictEqual(parseOriginalityHit({ collision_kind: 'contains' }).titleCollision, true);
  // 无同名 → 汇总为空串
  strictEqual(collisionSummaryText(summarizeHits([{ title: 'x' }])), '');
  // 页面：标签用 warn 系，不用 error 红
  const src = readFileSync(new URL('../src/components/InspirationDetailPage.tsx', import.meta.url), 'utf8');
  const seg = src.slice(src.indexOf('{h.titleCollision && ('), src.indexOf('data-hit-risk'));
  ok(/status-warn-bg/.test(seg) && /status-warn-fg/.test(seg), '同名标签用 warn 黄系');
  ok(!/status-error/.test(seg), '同名标签不要红');
});

test('W337：「命中作品」→「检索到的候选作品（N 条）」；「命中要素」→「我方要素（判定依据）」', () => {
  const src = readFileSync(new URL('../src/components/InspirationDetailPage.tsx', import.meta.url), 'utf8');
  ok(!src.includes('命中作品'), '旧标题必须消失');
  ok(!src.includes('>命中要素<'), '旧要素标题必须消失');
  ok(/\{CANDIDATES_HEADING\}（\{hitsView\.total\} 条）/.test(src), '标题带条数');
  ok(/\{OUR_ELEMENTS_HEADING\}/.test(src), '我方要素（判定依据）');
  ok(/其中 \{hitsView\.withEvidence\} 条有要素证据/.test(src), '部分有证据时补小字');
  strictEqual(CANDIDATES_HEADING, '检索到的候选作品');
  strictEqual(OUR_ELEMENTS_HEADING, '我方要素（判定依据）');
});

test('W337：诊断口径 —— unknown 才叫失败原因（红），其它叫检查诊断（中性）+ 人话', () => {
  const unk = parseCheckDiagnosis('insufficient_candidates:2/5;zero_result_queries=5/6', 'unknown');
  strictEqual(unk.heading, '失败原因');
  strictEqual(unk.tone, 'error');
  strictEqual(unk.text, 'insufficient_candidates:2/5;zero_result_queries=5/6', 'unknown 原样显示，不改写');

  const note = parseCheckDiagnosis('evidence=fulltext:2/snippet:1', 'passed');
  strictEqual(note.heading, '检查诊断');
  strictEqual(note.tone, 'neutral');
  strictEqual(note.text, '证据构成：正文 2 篇 / 摘要 1 条');

  const collide = parseCheckDiagnosis('title_collision:懒人听书', 'review');
  strictEqual(collide.text, '检测到同名作品（平台：懒人听书）');
  ok(!collide.text.includes('title_collision:'), '不把机器串原样抛给用户');

  const mixed = parseCheckDiagnosis('title_collision:懒人听书/喜马拉雅;evidence=fulltext:2/snippet:1', 'passed');
  ok(mixed.text.includes('检测到同名作品（平台：懒人听书 / 喜马拉雅）'));
  ok(mixed.text.includes('证据构成：正文 2 篇 / 摘要 1 条'));

  const inconsistent = parseCheckDiagnosis('judge_inconsistent', 'review');
  strictEqual(inconsistent.text, '两次判定结果不一致');

  // 认不出的片段保留（不丢信息），但仍中性
  const other = parseCheckDiagnosis('no_llm:TimeoutError', 'passed');
  strictEqual(other.tone, 'neutral');
  strictEqual(other.text, 'no_llm:TimeoutError');

  // 空 → 不渲染
  strictEqual(parseCheckDiagnosis('', 'passed').text, '');
  strictEqual(CHECK_DIAGNOSIS_HEADING, '检查诊断');
});

test('W337：页面里诊断不再一律挂红', () => {
  const src = readFileSync(new URL('../src/components/InspirationDetailPage.tsx', import.meta.url), 'utf8');
  const i = src.indexOf('parseCheckDiagnosis(oDetail.error');
  const seg = src.slice(i, i + 700);
  ok(/diag\.tone === 'error'/.test(seg), '按 tone 决定红/中性');
  ok(/status-error-fg/.test(seg) && /ink-500/.test(seg), '两档颜色都在');
  ok(/\{diag\.heading\}：\{diag\.text\}/.test(seg), '标题随状态切换');
});

// ================= W339 R22：检索式对象形态 + 同名汇总收敛 =================
test('W339：queries 是对象时渲染真实检索词（query / text），不再全是「（结构复杂，无法展开）」', () => {
  const REAL = [
    { latency_ms: 15718, layer: 'L1', ok: true, query: '剑骨焚天 小说', raw_result_count: 42,
      result_count: 5, retried: false,
      search_terms: ['剑骨焚天 小说', '《剑骨焚天》作者 简介 起点', '剑骨焚天 苏斩 小说 作者', '"剑骨焚天" 小说 完整版 章节 阅读'],
      tokens: 6722, web_search_calls: 4 },
    { latency_ms: 16646, layer: 'L2', ok: true, query: '青云宗外门弟子 天生剑骨 剑骨可 小说',
      result_count: 5, search_terms: ['青云宗 外门弟子 天生剑骨 小说', '"天生剑骨" 青云宗 外门弟子 剑骨'] },
  ];
  const items = formatQueryItems(REAL);
  strictEqual(items.length, 2);
  strictEqual(items[0].text, '剑骨焚天 小说');
  strictEqual(items[1].text, '青云宗外门弟子 天生剑骨 剑骨可 小说');
  ok(!items.some(i => i.text === COMPLEX_TEXT), '不能退化成「结构复杂」');
  // 4 条变体 → 超过 3 条用「（含 …）」
  strictEqual(items[0].variants, '另发 4 条变体（含 剑骨焚天 小说 ｜ 《剑骨焚天》作者 简介 起点 ｜ 剑骨焚天 苏斩 小说 作者）');
  // 2 条变体 → 逐条列出
  strictEqual(items[1].variants, '另发 2 条变体：青云宗 外门弟子 天生剑骨 小说 ｜ "天生剑骨" 青云宗 外门弟子 剑骨');
  // 页面：变体是小字一行、旧区块没被删
  const src = readFileSync(new URL('../src/components/InspirationDetailPage.tsx', import.meta.url), 'utf8');
  ok(/formatQueryItems\(oDetail\.queries\)/.test(src), '页面用 formatQueryItems');
  ok(/data-query-variants/.test(src), '变体行有独立元素与小字样式');
  ok(/text-\[10\.5px\] text-ink-500 mt-0\.5/.test(src), '变体比主行小一档');
  ok(/\{q\.text\}/.test(src), '主行渲染检索词');
});

test('W339：旧数据（纯字符串数组）与混合形态仍正常渲染', () => {
  const items = formatQueryItems(['剑骨焚天 小说', { query: '青云宗 外门弟子' }, '']);
  strictEqual(items.length, 2);
  strictEqual(items[0].text, '剑骨焚天 小说');
  strictEqual(items[0].variants, '');
  strictEqual(items[1].text, '青云宗 外门弟子');
  // 旧字符串数组的行为保持：空串跳过
  deepStrictEqual(formatQueries(['a', '', 'b']), ['a', 'b']);
  // text 字段兜底；没有检索词字段时退回旧的 oneLevelText（扁平对象是「键：值」）
  strictEqual(formatQueryItems([{ text: '某检索词' }])[0].text, '某检索词');
  strictEqual(formatQueryItems([{ layer: 'L1', ok: true }])[0].text, 'layer：L1；ok：true');
  // 嵌套结构（无任何检索词字段）才回退占位
  strictEqual(formatQueryItems([{ meta: { a: { b: 1 } } }])[0].text, COMPLEX_TEXT);
  strictEqual(formatQueryItems([{ query: 'x', search_terms: [] }])[0].variants, '');
});

test('W339：同名汇总用 collision_title + platform，不用候选完整标题', () => {
  const hits = [
    { title: '剑骨焚天有声小说全集（共127集） - 清禾言蹊、喜马拉雅演播 - 懒人听书',
      platform: 'www.lanrentingshu.com', title_collision: true, collision_title: '剑骨焚天' },
  ];
  strictEqual(collisionSummaryText(summarizeHits(hits)),
    '检测到 1 条同名作品：剑骨焚天（www.lanrentingshu.com）');
  // 标签仍然用原名（卡片上不变）
  strictEqual(summarizeHits(hits).views[0].collisionTitle, '剑骨焚天');
});

test('W339：同名多条最多列 3 条，多的写「等 N 条」；collision_title 缺失回退候选标题', () => {
  const many = Array.from({ length: 5 }, (_, i) => ({
    title: `候选标题 ${i + 1}`, platform: `平台 ${i + 1}`, title_collision: true, collision_title: `同名 ${i + 1}`,
  }));
  strictEqual(collisionSummaryText(summarizeHits(many)),
    '检测到 5 条同名作品：同名 1（平台 1）、同名 2（平台 2）、同名 3（平台 3） 等 5 条');
  // 缺失 collision_title → 回退候选标题
  const fallback = [{ title: '候选原名', platform: '平台A', title_collision: true }];
  strictEqual(collisionSummaryText(summarizeHits(fallback)), '检测到 1 条同名作品：候选原名（平台A）');
});
