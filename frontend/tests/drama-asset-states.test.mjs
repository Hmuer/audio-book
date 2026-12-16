/**
 * W239 资产 state 级重出图 纯逻辑回归。
 * 纯 node：`node --test tests/drama-asset-states.test.mjs`
 * 逻辑与 frontend/src/lib/drama.ts 同源（内联镜像）。
 */
import { deepStrictEqual, ok, strictEqual } from 'node:assert';
import { test } from 'node:test';

function assetStateRows(asset) {
  const a = asset || {};
  const arr = Array.isArray(a.states) ? a.states : [];
  const defaultId = a.default_state_id != null ? Number(a.default_state_id) : null;
  return arr.map((st) => {
    const id = Number(st?.id);
    if (!Number.isFinite(id)) return null;
    const key = String(st?.state_key || '');
    return {
      id, key,
      label: String(st?.label || key || '默认'),
      version: Number(st?.version) || 1,
      hasImage: !!String(st?.image_path || '').trim(),
      status: String(st?.image_status || ''),
      isDefault: defaultId != null ? id === defaultId : key === 'default',
    };
  }).filter(Boolean);
}
function shouldShowStateRows(rows) { return rows.length > 1; }
function stateButtonLabel(hasImage) { return hasImage ? '重新生成这套' : '生成这套的图'; }
function assetLevelButtonLabel(hasImage) { return hasImage ? '重新生成默认状态的图' : '生成默认状态的图'; }
function stateConfirmText(label) {
  return `重出「${label}」这一套会消耗积分；只影响这一套，其它状态不动；旧图不会被覆盖（保留为历史版本）。`;
}
function stateRowModel(hasImage, busy) {
  return { label: busy ? '生成中…' : stateButtonLabel(hasImage), disabled: busy, running: busy };
}
function parseStateRegen(resp) {
  const status = String(resp?.status || '') === 'running' ? 'running' : 'accepted';
  const v = Number(resp?.version);
  return { status, deduplicated: !!resp?.deduplicated, version: Number.isFinite(v) ? v : null };
}
function stateRegenErrorText(body, fallback = '提交失败') {
  const nested = (body?.detail && typeof body.detail === 'object') ? body.detail : null;
  const code = String(nested?.code || body?.code || '');
  const msg = String((typeof body?.detail === 'string' ? body.detail : '') || nested?.detail || '');
  const map = {
    ASSET_STATE_NOT_FOUND: '状态版本不存在或不属于该资产',
    IMAGE_PROVIDER_MISSING: '未配置图片模型，无法出图',
    IMAGE_COST_UNKNOWN: '图片单价未知，已拒绝出图（避免不明扣费）',
    BUDGET_EXCEEDED: '预算不足，已拒绝出图',
  };
  if (code && map[code]) return map[code];
  return msg || fallback;
}

const MULTI = {
  id: 1, name: '陈砚', kind: 'character', default_state_id: 10,
  states: [
    { id: 10, state_key: 'default', label: '默认', version: 2, image_path: '/a.png', image_status: 'ready' },
    { id: 11, state_key: 'morning', label: 'morning', version: 1, image_path: '', image_status: 'pending' },
    { id: 12, state_key: 'bloody', label: 'bloody', version: 3, image_path: '/b.png', image_status: 'ready' },
  ],
};
const SINGLE = {
  id: 2, name: '林晚', kind: 'character', default_state_id: 20,
  states: [{ id: 20, state_key: 'default', label: '默认', version: 1, image_path: '', image_status: 'pending' }],
};

// ---------- 1. 单状态 / 多状态布局 ----------
test('布局：多状态才展开每套一行；单状态不套多余层级', () => {
  const multi = assetStateRows(MULTI);
  strictEqual(multi.length, 3);
  strictEqual(shouldShowStateRows(multi), true);
  const single = assetStateRows(SINGLE);
  strictEqual(single.length, 1);
  strictEqual(shouldShowStateRows(single), false, '单状态不显示多余层级');
  strictEqual(shouldShowStateRows(assetStateRows({})), false, '没有 states 时也不展开');
});

test('布局：行上带状态名 / 版本号 / 有无图 / 默认标记', () => {
  const rows = assetStateRows(MULTI);
  deepStrictEqual(rows.map(r => r.label), ['默认', 'morning', 'bloody']);
  deepStrictEqual(rows.map(r => r.version), [2, 1, 3]);
  deepStrictEqual(rows.map(r => r.hasImage), [true, false, true]);
  deepStrictEqual(rows.map(r => r.isDefault), [true, false, false]);
  // 脏数据丢弃
  strictEqual(assetStateRows({ states: [{ id: 'x' }, null, { id: 5 }] }).length, 1);
  strictEqual(assetStateRows(null).length, 0);
});

// ---------- 2. 按钮三态文案 ----------
test('按钮文案：无图「生成这套的图」/ 有图「重新生成这套」/ 进行中「生成中…」', () => {
  strictEqual(stateButtonLabel(false), '生成这套的图');
  strictEqual(stateButtonLabel(true), '重新生成这套');
  strictEqual(stateRowModel(false, false).label, '生成这套的图');
  strictEqual(stateRowModel(true, false).label, '重新生成这套');
  strictEqual(stateRowModel(true, true).label, '生成中…');
  // 资产级按钮要说清是默认状态
  strictEqual(assetLevelButtonLabel(false), '生成默认状态的图');
  strictEqual(assetLevelButtonLabel(true), '重新生成默认状态的图');
});

// ---------- 3. 二次确认文案 ----------
test('二次确认：写明计费 / 只影响这一套 / 旧图不覆盖', () => {
  const t = stateConfirmText('bloody');
  ok(t.includes('会消耗积分'), t);
  ok(t.includes('只影响这一套'), t);
  ok(t.includes('其它状态不动'), t);
  ok(t.includes('旧图不会被覆盖'), t);
  ok(t.includes('bloody'), t);
});

// ---------- 4. running 时禁用 ----------
test('running：按钮禁用且标记进行中', () => {
  const idle = stateRowModel(true, false);
  strictEqual(idle.disabled, false);
  strictEqual(idle.running, false);
  const busy = stateRowModel(true, true);
  strictEqual(busy.disabled, true);
  strictEqual(busy.running, true);
});

// ---------- 5. 返回三态 ----------
test('返回解析：accepted / running 与去重标记、目标版本', () => {
  const accepted = parseStateRegen({ status: 'accepted', queued: true, accepted: true, deduplicated: false, version: 3 });
  strictEqual(accepted.status, 'accepted');
  strictEqual(accepted.deduplicated, false);
  strictEqual(accepted.version, 3);

  const running = parseStateRegen({ status: 'running', accepted: false, deduplicated: true, version: 3 });
  strictEqual(running.status, 'running');
  strictEqual(running.deduplicated, true, '重复点击不重复扣费');

  strictEqual(parseStateRegen({}).status, 'accepted', '缺字段按受理处理，不臆造 running');
  strictEqual(parseStateRegen({ version: 'x' }).version, null);
});

// ---------- 6. 错误码 ----------
test('错误码：后端真实 code 翻成中文；未知 code 用原文', () => {
  strictEqual(stateRegenErrorText({ detail: { detail: '状态版本不存在或不属于该资产', code: 'ASSET_STATE_NOT_FOUND' } }),
    '状态版本不存在或不属于该资产');
  strictEqual(stateRegenErrorText({ detail: { code: 'IMAGE_PROVIDER_MISSING' } }), '未配置图片模型，无法出图');
  strictEqual(stateRegenErrorText({ detail: { code: 'IMAGE_COST_UNKNOWN' } }), '图片单价未知，已拒绝出图（避免不明扣费）');
  strictEqual(stateRegenErrorText({ detail: { code: 'BUDGET_EXCEEDED' } }), '预算不足，已拒绝出图');
  strictEqual(stateRegenErrorText({ detail: { detail: '别的错误', code: 'SOMETHING_NEW' } }), '别的错误');
  strictEqual(stateRegenErrorText(null, '提交失败'), '提交失败');
});
