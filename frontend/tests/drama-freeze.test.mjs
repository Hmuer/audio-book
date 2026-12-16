/**
 * W247 项目冻结 纯逻辑回归。
 * 纯 node：`node --test tests/drama-freeze.test.mjs`
 * 逻辑与 frontend/src/lib/drama.ts 同源（内联镜像）。
 */
import { ok, strictEqual } from 'node:assert';
import { test } from 'node:test';

const FROZEN_TIP = '项目已冻结，禁止生成';
const PAID_ACTIONS = [
  'stage', 'shot_image', 'shot_audio', 'shot_video',
  'asset_image', 'asset_state_image', 'download', 'unblock',
];

function parseFrozen(project) {
  const p = project || {};
  const at = typeof p.frozen_at === 'string' ? p.frozen_at : '';
  const reason = typeof p.frozen_reason === 'string' ? p.frozen_reason : '';
  return { frozen: !!at, reason, at };
}
function frozenBannerText(f, fmtTime) {
  if (!f.frozen) return '';
  const reason = f.reason || '未填写原因';
  const when = f.at ? (fmtTime ? fmtTime(f.at) : f.at) : '未知时间';
  return `已冻结：${reason} · 冻结于 ${when}`;
}
function unfreezeConfirmText(reason) {
  return `解冻后项目会恢复计费，所有生成入口重新可用${reason ? `（冻结原因：${reason}）` : ''}。确认解冻？`;
}
function parseFrozenError(body) {
  if (!body || typeof body !== 'object') return { frozen: false, reason: '' };
  const nested = (body.detail && typeof body.detail === 'object') ? body.detail : null;
  const code = String(nested?.code || body.code || '');
  if (code !== 'PROJECT_FROZEN') return { frozen: false, reason: '' };
  const msg = (typeof body.detail === 'string' ? body.detail : '') || String(nested?.detail || '');
  return { frozen: true, reason: msg };
}
function isPaidAction(action) { return PAID_ACTIONS.includes(action); }
function actionDisabled(frozen, action) { return frozen && isPaidAction(action); }

// ---------- 1. 冻结红条 ----------
test('冻结红条：已冻结：{原因} · 冻结于 {时间}；未冻结不出文案', () => {
  const f = parseFrozen({ frozen_at: '2026-12-16T10:00:00Z', frozen_reason: '预算冻结' });
  strictEqual(f.frozen, true);
  strictEqual(frozenBannerText(f, () => '2026/12/16 18:00:00'), '已冻结：预算冻结 · 冻结于 2026/12/16 18:00:00');
  // 缺原因 / 缺时间不编造
  strictEqual(frozenBannerText({ frozen: true, reason: '', at: '' }), '已冻结：未填写原因 · 冻结于 未知时间');
  // 未冻结
  strictEqual(parseFrozen({}).frozen, false);
  strictEqual(parseFrozen({ frozen_reason: 'x' }).frozen, false, '只有 reason 不算冻结');
  strictEqual(parseFrozen(null).frozen, false);
  strictEqual(frozenBannerText({ frozen: false, reason: '', at: '' }), '');
});

// ---------- 2. 按钮禁用与提示 ----------
test('按钮禁用：冻结时所有计费入口禁用，并给统一提示', () => {
  for (const a of PAID_ACTIONS) {
    strictEqual(actionDisabled(true, a), true, `${a} 应禁用`);
    strictEqual(actionDisabled(false, a), false, `${a} 未冻结时照常`);
  }
  strictEqual(FROZEN_TIP, '项目已冻结，禁止生成');
});

test('文本类动作不冻结：编辑 / 版本 / 提示词 / 查看仍可用', () => {
  for (const a of ['content_edit', 'content_version', 'prompt_edit', 'view', 'stats', 'qa_view']) {
    strictEqual(actionDisabled(true, a), false, `${a} 不应被冻结禁用`);
  }
  strictEqual(isPaidAction('content_edit'), false);
});

// ---------- 3. PROJECT_FROZEN 兜底 ----------
test('错误兜底：识别 PROJECT_FROZEN 并取出原因', () => {
  const nested = parseFrozenError({ detail: { detail: '项目已冻结：预算冻结', code: 'PROJECT_FROZEN' } });
  strictEqual(nested.frozen, true);
  strictEqual(nested.reason, '项目已冻结：预算冻结');
  const flat = parseFrozenError({ code: 'PROJECT_FROZEN', detail: '项目已冻结' });
  strictEqual(flat.frozen, true);
  strictEqual(flat.reason, '项目已冻结');
  strictEqual(parseFrozenError({ detail: { code: 'BUDGET_EXCEEDED' } }).frozen, false);
  strictEqual(parseFrozenError(null).frozen, false);
  strictEqual(parseFrozenError('x').frozen, false);
});

// ---------- 4. 解冻确认 ----------
test('解冻确认：写明恢复计费并带上冻结原因', () => {
  const t = unfreezeConfirmText('预算冻结');
  ok(t.includes('恢复计费'), t);
  ok(t.includes('所有生成入口重新可用'), t);
  ok(t.includes('预算冻结'), t);
  const noReason = unfreezeConfirmText('');
  ok(noReason.includes('恢复计费'));
  ok(!noReason.includes('冻结原因：'), noReason);
});

// ---------- 5. 未冻结无变化 ----------
test('未冻结：界面与现在完全一致（不新增噪音）', () => {
  const p = parseFrozen({ id: 'dp1', title: 'x' });
  strictEqual(p.frozen, false);
  strictEqual(frozenBannerText(p), '');
  for (const a of PAID_ACTIONS) strictEqual(actionDisabled(false, a), false);
});
