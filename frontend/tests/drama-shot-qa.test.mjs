/**
 * W235 质检可见 + 人工决定重跑 纯逻辑回归。
 * 纯 node：`node --test tests/drama-shot-qa.test.mjs`
 * 逻辑与 frontend/src/lib/drama.ts 同源（内联镜像）。
 */
import { deepStrictEqual, ok, strictEqual } from 'node:assert';
import { test } from 'node:test';

const UNKNOWN_LABEL = '未知';
const pickStr = (v) => (typeof v === 'string' ? v : '');

function issueChipMeta(kind) {
  if (kind === 'scene_l0') return { label: '场景数据问题 L0', tone: 'bad' };
  if (kind === 'scene_l1') return { label: '场景数据告警 L1', tone: 'warn' };
  return { label: '图像质检告警', tone: 'warn' };
}

function parseShotQa(shot) {
  const s = shot || {};
  const qa = (s.image_qa && typeof s.image_qa === 'object') ? s.image_qa : null;
  const gate = (qa && qa.scene_gate && typeof qa.scene_gate === 'object') ? qa.scene_gate : null;
  const issues = [];
  for (const it of (Array.isArray(gate?.issues) ? gate.issues : [])) {
    const kind = String(it?.kind || '').toUpperCase() === 'L0' ? 'scene_l0' : 'scene_l1';
    issues.push({ kind, rule: pickStr(it?.rule), text: pickStr(it?.msg) || pickStr(it?.detail) });
  }
  for (const it of (Array.isArray(qa?.issues) ? qa.issues : [])) {
    issues.push({ kind: 'image_qa', rule: pickStr(it?.rule) || pickStr(it?.code), text: pickStr(it?.detail) || pickStr(it?.msg) });
  }
  const sceneL0 = issues.filter(i => i.kind === 'scene_l0').length;
  const sceneL1 = issues.filter(i => i.kind === 'scene_l1').length;
  const imageQa = issues.filter(i => i.kind === 'image_qa').length;
  const effective = pickStr(s.image_prompt_effective);
  const ai = pickStr(s.image_prompt);
  const override = pickStr(s.image_prompt_override);
  const promptUnknown = !('image_prompt_effective' in s) && !('image_prompt' in s);
  return {
    hasIssue: issues.length > 0, sceneL0, sceneL1, imageQa, issues,
    gateAt: pickStr(gate?.at), qaAt: pickStr(qa?.created_at),
    promptVersion: pickStr(s.image_prompt_version) || UNKNOWN_LABEL,
    unknown: qa == null,
    effective: effective || ai, ai, override,
    overrideActive: !!override.trim(), promptUnknown,
  };
}

function qaSummaryOf(shots) {
  const arr = Array.isArray(shots) ? shots : [];
  const out = { total: arr.length, withIssue: 0, sceneL0: 0, sceneL1: 0, imageQa: 0, unknownShots: 0 };
  for (const s of arr) {
    const v = parseShotQa(s);
    if (v.unknown) out.unknownShots += 1;
    if (v.hasIssue) out.withIssue += 1;
    if (v.sceneL0 > 0) out.sceneL0 += 1;
    if (v.sceneL1 > 0) out.sceneL1 += 1;
    if (v.imageQa > 0) out.imageQa += 1;
  }
  return out;
}

function parseQaSummary(raw) {
  if (!raw || typeof raw !== 'object') return null;
  const n = (k) => { const v = Number(raw[k]); return Number.isFinite(v) ? v : null; };
  const total = n('total') ?? n('shot_count');
  const sceneL0 = n('scene_l0') ?? n('scene_gate_l0');
  const sceneL1 = n('scene_l1') ?? n('scene_gate_l1');
  const imageQa = n('image_qa') ?? n('image_qa_warn');
  const withIssue = n('with_issue') ?? n('issue_shots');
  if (total == null && sceneL0 == null && sceneL1 == null && imageQa == null) return null;
  return {
    total: total ?? 0,
    withIssue: withIssue ?? ((sceneL0 ?? 0) + (sceneL1 ?? 0) + (imageQa ?? 0)),
    sceneL0: sceneL0 ?? 0, sceneL1: sceneL1 ?? 0, imageQa: imageQa ?? 0,
    unknownShots: n('unknown_shots') ?? 0,
  };
}

function filterIssueShots(shots, onlyIssues) {
  const arr = Array.isArray(shots) ? shots : [];
  if (!onlyIssues) return arr;
  return arr.filter(s => parseShotQa(s).hasIssue);
}

function promptTabText(v, tab) {
  if (tab === 'ai') return v.ai;
  if (tab === 'override') return v.override;
  return v.effective;
}
function promptTabLabel(tab) {
  if (tab === 'ai') return 'AI 稿';
  if (tab === 'override') return '人工稿';
  return '本次生效的稿';
}
function shotRegenConfirm(overrideActive) {
  return `重出这一镜会消耗积分；用的是当前生效的提示词（${overrideActive ? '人工稿' : 'AI 稿'}）；不影响其它镜。`;
}

const SHOT_OK = { id: 1, idx: 1, image_qa: { status: 'pass', issues: [] }, image_prompt: 'AI 稿内容' };
const SHOT_L0 = {
  id: 2, idx: 2, image_prompt: 'AI 稿 2', image_prompt_version: 'tpl-v3',
  image_qa: {
    created_at: '2026-12-16 10:00:00',
    issues: [{ code: 'other', severity: 'warn', detail: '画面文字缺失', rule: 'IQ3_text' }],
    scene_gate: {
      mode: 'warn', at: '2026-12-16T09:00:00',
      issues: [{ kind: 'L0', rule: 'offscreen_words', msg: 'scene_desc 命中画外表述：另一端、传来' }],
    },
  },
};
const SHOT_L1 = {
  id: 3, idx: 3, image_prompt: 'AI 稿 3',
  image_qa: { scene_gate: { mode: 'warn', at: '2026-12-16T09:30:00', issues: [{ kind: 'L1', rule: 'long_shot', msg: '镜头偏长' }] } },
};

// ---------- 1. 问题筛选 ----------
test('问题筛选：只看有问题的镜时只保留有问题的', () => {
  const shots = [SHOT_OK, SHOT_L0, SHOT_L1];
  strictEqual(filterIssueShots(shots, false).length, 3, '关闭时全显示');
  const only = filterIssueShots(shots, true);
  deepStrictEqual(only.map(s => s.id), [2, 3]);
  strictEqual(filterIssueShots([], true).length, 0);
  strictEqual(filterIssueShots(null, true).length, 0);
});

test('问题筛选：没有 image_qa 的镜不算「有问题」（不臆测）', () => {
  const noQa = { id: 9, idx: 9, image_prompt: 'x' };
  strictEqual(parseShotQa(noQa).hasIssue, false);
  strictEqual(parseShotQa(noQa).unknown, true, '字段缺失标未知');
  strictEqual(filterIssueShots([noQa], true).length, 0);
});

// ---------- 2. 问题标签映射 ----------
test('问题标签映射：L0 / L1 / 图像质检 三类文案与语气', () => {
  deepStrictEqual(issueChipMeta('scene_l0'), { label: '场景数据问题 L0', tone: 'bad' });
  deepStrictEqual(issueChipMeta('scene_l1'), { label: '场景数据告警 L1', tone: 'warn' });
  deepStrictEqual(issueChipMeta('image_qa'), { label: '图像质检告警', tone: 'warn' });
});

test('问题解析：保留原因原文、规则名与发生时间', () => {
  const v = parseShotQa(SHOT_L0);
  strictEqual(v.hasIssue, true);
  strictEqual(v.sceneL0, 1);
  strictEqual(v.imageQa, 1);
  const l0 = v.issues.find(i => i.kind === 'scene_l0');
  strictEqual(l0.rule, 'offscreen_words');
  strictEqual(l0.text, 'scene_desc 命中画外表述：另一端、传来');
  const iq = v.issues.find(i => i.kind === 'image_qa');
  strictEqual(iq.rule, 'IQ3_text');
  strictEqual(iq.text, '画面文字缺失');
  strictEqual(v.gateAt, '2026-12-16T09:00:00');
  strictEqual(v.qaAt, '2026-12-16 10:00:00');
  strictEqual(v.promptVersion, 'tpl-v3');
  strictEqual(parseShotQa(SHOT_OK).hasIssue, false);
  strictEqual(parseShotQa(SHOT_OK).promptVersion, UNKNOWN_LABEL, '模板版本缺失标未知');
});

// ---------- 3. 概览统计 ----------
test('概览统计：按「有该类问题的镜数」计，不是问题条数', () => {
  const s = qaSummaryOf([SHOT_OK, SHOT_L0, SHOT_L1]);
  strictEqual(s.total, 3);
  strictEqual(s.withIssue, 2);
  strictEqual(s.sceneL0, 1);
  strictEqual(s.sceneL1, 1);
  strictEqual(s.imageQa, 1);
  strictEqual(s.unknownShots, 0);
  strictEqual(qaSummaryOf([{ id: 9 }]).unknownShots, 1);
});

test('概览统计：后端 qa-summary 形状不认时返回 null（回退本地聚合）', () => {
  strictEqual(parseQaSummary(null), null);
  strictEqual(parseQaSummary({}), null);
  strictEqual(parseQaSummary({ foo: 1 }), null);
  const ok = parseQaSummary({ total: 10, scene_l0: 2, scene_l1: 3, image_qa: 1, with_issue: 5 });
  strictEqual(ok.total, 10);
  strictEqual(ok.sceneL0, 2);
  strictEqual(ok.withIssue, 5);
});

// ---------- 4. AI 稿 / 人工稿切换 ----------
test('三稿切换：默认看生效稿；人工稿存在时标记生效', () => {
  const base = parseShotQa(SHOT_L0);
  strictEqual(promptTabText(base, 'effective'), 'AI 稿 2');
  strictEqual(promptTabText(base, 'ai'), 'AI 稿 2');
  strictEqual(promptTabText(base, 'override'), '');
  strictEqual(base.overrideActive, false);
  deepStrictEqual(
    ['effective', 'ai', 'override'].map(promptTabLabel),
    ['本次生效的稿', 'AI 稿', '人工稿'],
  );

  const withOverride = parseShotQa({
    ...SHOT_L0, image_prompt_effective: '人工改过的稿', image_prompt_override: '人工改过的稿',
  });
  strictEqual(promptTabText(withOverride, 'effective'), '人工改过的稿', '生效稿以 effective 为准');
  strictEqual(promptTabText(withOverride, 'override'), '人工改过的稿');
  strictEqual(withOverride.overrideActive, true);

  const cleared = parseShotQa({ ...SHOT_L0, image_prompt_override: '   ' });
  strictEqual(cleared.overrideActive, false, '清除后回到 AI 稿');
  strictEqual(parseShotQa({ id: 1 }).promptUnknown, true, '提示词字段全缺标未知');
});

// ---------- 5. 保存 / 清除 override ----------
test('保存与清除人工稿：请求体语义（PUT image_prompt_override）', () => {
  const body = (override) => JSON.parse(JSON.stringify({ image_prompt_override: override }));
  deepStrictEqual(body('人工改过的稿'), { image_prompt_override: '人工改过的稿' });
  deepStrictEqual(body(null), { image_prompt_override: null }, '清除传 null');
  // 保存后该镜的 override 生效，状态标记随之变化
  const saved = parseShotQa({ ...SHOT_L0, image_prompt_override: '新稿', image_prompt_effective: '新稿' });
  strictEqual(saved.overrideActive, true);
  strictEqual(saved.effective, '新稿');
});

// ---------- 6. 重出二次确认文案 ----------
test('重出确认文案：写明计费 / 用哪份稿 / 不影响其它镜', () => {
  const ai = shotRegenConfirm(false);
  ok(ai.includes('会消耗积分'), ai);
  ok(ai.includes('AI 稿'), ai);
  ok(ai.includes('不影响其它镜'), ai);

  const human = shotRegenConfirm(true);
  ok(human.includes('人工稿'), human);
  ok(human.includes('会消耗积分'));
});
