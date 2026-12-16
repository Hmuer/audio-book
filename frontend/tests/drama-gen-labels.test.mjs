/**
 * W232 生成/重新生成文案规则回归。
 * 纯 node：`node --test tests/drama-gen-labels.test.mjs`
 * 逻辑与 frontend/src/lib/drama.ts 同源（内联镜像）。
 */
import { deepStrictEqual, ok, strictEqual } from 'node:assert';
import { test } from 'node:test';

function genStateOf(flags) {
  if (!flags.length) return 'none';
  const has = flags.filter(Boolean).length;
  if (has === 0) return 'none';
  return has === flags.length ? 'all' : 'partial';
}

function singleGenAction(has, noun, opts) {
  const cost = opts?.cost ?? '按实际扣费';
  if (!has) return { label: `生成${noun}`, confirm: `开始生成${noun}？会消耗积分（${cost}）。` };
  const effect = opts?.overwrite === false ? `会新出一版${noun}，旧图保留不覆盖` : `会覆盖现有${noun}`;
  return { label: `重新生成${noun}`, confirm: `${effect}。会消耗积分（${cost}）。` };
}

function batchGenActions(state, noun, opts) {
  const cost = opts.cost ?? '按实际扣费';
  const { missing, total } = opts;
  if (state === 'none') {
    return {
      fill: { label: `生成${noun}`, confirm: `开始生成${noun}（共 ${total} 个）？会消耗积分（${cost}）。` },
      regenAll: null, statusText: '',
    };
  }
  if (state === 'partial') {
    return {
      fill: {
        label: `生成缺失的${noun}（${missing}/${total}）`,
        confirm: `只补 ${missing} 个还没有的${noun}，已有的不动。会消耗积分（${cost}）。`,
      },
      regenAll: {
        label: `重新生成全部${noun}`,
        confirm: `会覆盖现有 ${total - missing} 个${noun}，并补齐其余 ${missing} 个。会消耗积分（${cost}）。`,
      },
      statusText: `已有 ${total - missing}/${total} 个${noun}`,
    };
  }
  return {
    fill: null,
    regenAll: {
      label: `重新生成全部${noun}`,
      confirm: `会覆盖现有全部 ${total} 个${noun}。会消耗积分（${cost}）。`,
    },
    statusText: `全部 ${total} 个${noun}已就绪`,
  };
}

// ---------- 状态推导 ----------
test('genStateOf：无产物 / 部分有 / 全部有', () => {
  strictEqual(genStateOf([]), 'none');
  strictEqual(genStateOf([false, false]), 'none');
  strictEqual(genStateOf([true, false, false]), 'partial');
  strictEqual(genStateOf([true, true]), 'all');
  strictEqual(genStateOf([true]), 'all');
});

// ---------- 单对象 ----------
test('单对象：无产物 → 「生成 X」+「开始生成」；有产物 → 「重新生成 X」+「会覆盖现有 X」', () => {
  const none = singleGenAction(false, '定妆图');
  strictEqual(none.label, '生成定妆图');
  ok(none.confirm.startsWith('开始生成定妆图？'), none.confirm);
  ok(none.confirm.includes('会消耗积分'), none.confirm);

  const has = singleGenAction(true, '定妆图');
  strictEqual(has.label, '重新生成定妆图');
  ok(has.confirm.includes('会覆盖现有定妆图'), has.confirm);
  ok(has.confirm.includes('会消耗积分'), has.confirm);
});

test('单对象：overwrite=false 时不写「覆盖」（后端旧图保留）', () => {
  const a = singleGenAction(true, '定妆图', { overwrite: false });
  strictEqual(a.label, '重新生成定妆图');
  ok(a.confirm.includes('旧图保留不覆盖'), a.confirm);
  ok(!a.confirm.includes('会覆盖现有'), a.confirm);
});

test('单对象：代价文案可替换', () => {
  const a = singleGenAction(false, '本集剧本', { cost: '按 token 计费' });
  ok(a.confirm.includes('按 token 计费'), a.confirm);
});

// ---------- 批量 ----------
test('批量：全部无产物 → 只有「生成 X」，确认说「开始生成」', () => {
  const a = batchGenActions(genStateOf([false, false, false]), '定妆图', { missing: 3, total: 3 });
  strictEqual(a.fill.label, '生成定妆图');
  ok(a.fill.confirm.includes('开始生成'), a.fill.confirm);
  strictEqual(a.regenAll, null, '没有产物时不需要「重新生成全部」');
});

test('批量：部分有 → 「生成缺失的 X（n/total）」与「重新生成全部 X」两个明确动作', () => {
  const a = batchGenActions(genStateOf([true, false, false]), '定妆图', { missing: 2, total: 3 });
  strictEqual(a.fill.label, '生成缺失的定妆图（2/3）');
  ok(a.fill.confirm.includes('只补 2 个') && a.fill.confirm.includes('已有的不动'), a.fill.confirm);
  strictEqual(a.regenAll.label, '重新生成全部定妆图');
  ok(a.regenAll.confirm.includes('会覆盖现有 1 个'), a.regenAll.confirm);
  strictEqual(a.statusText, '已有 1/3 个定妆图');
});

test('批量：全部有 → 没有「补缺失」动作，只有「重新生成全部 X」', () => {
  const a = batchGenActions(genStateOf([true, true]), '本集分镜图', { missing: 0, total: 2 });
  strictEqual(a.fill, null);
  strictEqual(a.regenAll.label, '重新生成全部本集分镜图');
  ok(a.regenAll.confirm.includes('会覆盖现有全部 2 个'), a.regenAll.confirm);
  strictEqual(a.statusText, '全部 2 个本集分镜图已就绪');
});

test('批量：三种状态都不会出现含糊的单独「重新生成」', () => {
  for (const [flags, missing, total] of [
    [[false, false], 2, 2],
    [[true, false], 1, 2],
    [[true, true], 0, 2],
  ]) {
    const a = batchGenActions(genStateOf(flags), '定妆图', { missing, total });
    const labels = [a.fill?.label, a.regenAll?.label].filter(Boolean);
    for (const l of labels) {
      ok(l === '生成定妆图' || l.startsWith('生成缺失的') || l.startsWith('重新生成全部'),
        `含糊文案：${l}`);
    }
  }
});

test('批量：确认文案都写明计费', () => {
  for (const state of ['none', 'partial', 'all']) {
    const a = batchGenActions(state, '定妆图', { missing: 1, total: 2 });
    for (const act of [a.fill, a.regenAll]) {
      if (act) ok(act.confirm.includes('会消耗积分'), `${state}: ${act.confirm}`);
    }
  }
});
