/**
 * Lightweight TDD sanity tests for the inspiration feature (PS §4/§5/§7).
 * No jest needed: pure node. Run: `node --test tests/inspiration-status.test.mjs`
 *
 * The mapping logic mirrors frontend/src/lib/inspiration.ts (pure functions,
 * copied inline because plain node cannot import TS directly — same approach
 * as tests/api-error.test.mjs).
 *
 * Assertion groups:
 *   1. parseInspirationRoute: #/inspiration, #/inspiration/:id, #/drama/:id, non-match
 *   2. INSPIRATION_STATUS: new=cold(待评估) / adopted=ok(已采用) / rejected,superseded=muted
 *   3. blueOcean: 竞争度反向展示（100-62=38；clamp 到 0-100）
 *   4. TRIGGER_LABEL / RUN_STATUS / STAGE_LABEL 文案
 *   5. create 接口 422 响应的 missing_fields 提取
 */
import { deepStrictEqual, ok, strictEqual } from 'node:assert';
import { test } from 'node:test';

// --- mirror of lib/inspiration.ts parseInspirationRoute ---
function parseInspirationRoute(hash) {
  const h = hash.replace(/^#/, '');
  if (h === '/inspiration' || h === '/inspiration/') return { name: 'inspiration-list' };
  const mInsp = h.match(/^\/inspiration\/([^/]+)$/);
  if (mInsp) return { name: 'inspiration-detail', id: decodeURIComponent(mInsp[1]) };
  const mDrama = h.match(/^\/drama\/([^/]+)$/);
  if (mDrama) return { name: 'drama-detail', id: decodeURIComponent(mDrama[1]) };
  return null;
}

// --- mirror of lib/inspiration.ts mappings ---
const INSPIRATION_STATUS = {
  new: { label: '待评估', tone: 'cold' },
  adopted: { label: '已采用', tone: 'ok' },
  rejected: { label: '已淘汰', tone: 'muted' },
  superseded: { label: '已替代', tone: 'muted' },
};
function blueOcean(competition) {
  const c = Number(competition);
  if (!Number.isFinite(c)) return 0;
  return Math.max(0, Math.min(100, Math.round(100 - c)));
}
const TRIGGER_LABEL = { auto: '自动', manual: '手动', auto_catchup: '补跑' };
function triggerLabel(t) { return t ? (TRIGGER_LABEL[t] ?? t) : '—'; }
const RUN_STATUS = {
  running: { label: '生成中' },
  success: { label: '已完成' },
  failed: { label: '失败' },
};
const STAGE_LABEL = {
  collect: '采集', dedupe: '去重', score: '打分', distill: '提炼',
  persist: '入库', done: '完成', failed: '失败',
};

// --- mirror of api.ts _inspirationCreate 422 branch (missing_fields 提取) ---
// 入参为返回响应 JSON 的 thunk（对应真实代码里的 await res.json()）
async function parse422(jsonThunk) {
  const j = await jsonThunk();
  let msg = '字段校验未通过';
  let missing = [];
  const d = j?.detail;
  if (typeof d === 'string') msg = d;
  else if (d && typeof d === 'object' && typeof d.message === 'string') msg = d.message;
  else if (d) msg = JSON.stringify(d);
  if (Array.isArray(j?.missing_fields)) missing = j.missing_fields.map(String);
  return { msg, missing };
}

// ============ 1. 路由解析 ============
test('路由：#/inspiration 解析为灵感库列表', () => {
  deepStrictEqual(parseInspirationRoute('#/inspiration'), { name: 'inspiration-list' });
  deepStrictEqual(parseInspirationRoute('#/inspiration/'), { name: 'inspiration-list' });
});

test('路由：#/inspiration/:id 解析为灵感详情', () => {
  deepStrictEqual(parseInspirationRoute('#/inspiration/42'), { name: 'inspiration-detail', id: '42' });
  deepStrictEqual(parseInspirationRoute('#/inspiration/abc-123'), { name: 'inspiration-detail', id: 'abc-123' });
});

test('路由：#/drama/:id 解析为漫剧草稿详情', () => {
  deepStrictEqual(parseInspirationRoute('#/drama/dp_x9'), { name: 'drama-detail', id: 'dp_x9' });
});

test('路由：非灵感 hash 返回 null，不影响既有路由', () => {
  strictEqual(parseInspirationRoute('#/novel'), null);
  strictEqual(parseInspirationRoute('#/novel/job_1'), null);
  strictEqual(parseInspirationRoute('#/audiobooks'), null);
  strictEqual(parseInspirationRoute('#/daily/2026-12-06'), null);
  strictEqual(parseInspirationRoute(''), null);
});

// ============ 2. 灵感状态映射（§5.1） ============
test('状态映射：new=cold(待评估)、adopted=ok(已采用)', () => {
  strictEqual(INSPIRATION_STATUS.new.label, '待评估');
  strictEqual(INSPIRATION_STATUS.new.tone, 'cold');
  strictEqual(INSPIRATION_STATUS.adopted.label, '已采用');
  strictEqual(INSPIRATION_STATUS.adopted.tone, 'ok');
});

test('状态映射：rejected / superseded 均为 muted 文案区分', () => {
  strictEqual(INSPIRATION_STATUS.rejected.label, '已淘汰');
  strictEqual(INSPIRATION_STATUS.rejected.tone, 'muted');
  strictEqual(INSPIRATION_STATUS.superseded.label, '已替代');
  strictEqual(INSPIRATION_STATUS.superseded.tone, 'muted');
  ok(INSPIRATION_STATUS.rejected.label !== INSPIRATION_STATUS.superseded.label, '淘汰与替代文案不能混用');
});

// ============ 3. 蓝海度（§5.2：竞争度反向展示） ============
test('蓝海度 = 100 - 竞争度', () => {
  strictEqual(blueOcean(62), 38);
  strictEqual(blueOcean(0), 100);
  strictEqual(blueOcean(100), 0);
});

test('蓝海度：越界 clamp 且非法输入归零', () => {
  strictEqual(blueOcean(120), 0);
  strictEqual(blueOcean(-10), 100);
  strictEqual(blueOcean(undefined), 0);
  strictEqual(blueOcean('not-a-number'), 0);
});

// ============ 4. 运行文案 ============
test('触发方式文案：auto/manual/auto_catchup', () => {
  strictEqual(triggerLabel('auto'), '自动');
  strictEqual(triggerLabel('manual'), '手动');
  strictEqual(triggerLabel('auto_catchup'), '补跑');
  strictEqual(triggerLabel(null), '—');
});

test('运行状态与阶段文案', () => {
  strictEqual(RUN_STATUS.running.label, '生成中');
  strictEqual(RUN_STATUS.success.label, '已完成');
  strictEqual(RUN_STATUS.failed.label, '失败');
  strictEqual(STAGE_LABEL.collect, '采集');
  strictEqual(STAGE_LABEL.dedupe, '去重');
  strictEqual(STAGE_LABEL.score, '打分');
  strictEqual(STAGE_LABEL.distill, '提炼');
  strictEqual(STAGE_LABEL.persist, '入库');
});

// ============ 5. 一键创建 422 → missing_fields（§7.8） ============
test('422 响应：string detail + missing_fields 数组', async () => {
  const r = await parse422(async () => ({
    detail: '主题不足 200 字，无法直接创建',
    missing_fields: ['theme'],
  }));
  strictEqual(r.msg, '主题不足 200 字，无法直接创建');
  deepStrictEqual(r.missing, ['theme']);
});

test('422 响应：object detail 与多字段 missing_fields', async () => {
  const r = await parse422(async () => ({
    detail: { message: 'audience 非法、题材不在库中' },
    missing_fields: ['audience', 'genre'],
  }));
  strictEqual(r.msg, 'audience 非法、题材不在库中');
  deepStrictEqual(r.missing, ['audience', 'genre']);
});

test('422 响应：缺 missing_fields 时降级为空数组', async () => {
  const r = await parse422(async () => ({ detail: '校验失败' }));
  strictEqual(r.msg, '校验失败');
  deepStrictEqual(r.missing, []);
});
