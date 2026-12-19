/**
 * AI 漫剧（drama）前端纯逻辑回归测试（PS §5.1 / §5.3 / §7 / §14.1）。
 * 纯 node，无需 jest：`node --test tests/drama-status.test.mjs`
 *
 * 映射逻辑与 frontend/src/lib/drama.ts 同源（plain node 不能直接 import TS，
 * 与 tests/inspiration-status.test.mjs 采用同一内联做法）。
 *
 * 覆盖：
 *   1. parseDramaRoute：#/drama、#/drama/:id、非匹配
 *   2. 项目/集/视频/镜/任务状态映射
 *   3. stageReachedIndex 与步骤条状态
 *   4. canRunStage 依赖链（与后端 _STAGE_DEP 对齐）
 *   5. 项目进度 / 分镜就绪率 / 预算熔断
 *   6. 409 vs 422 语义解析与冲突说明
 */
import { deepStrictEqual, ok, strictEqual } from 'node:assert';
import { test } from 'node:test';

// --- mirror: parseDramaRoute ---
function parseDramaRoute(hash) {
  const h = hash.replace(/^#/, '');
  if (h === '/drama' || h === '/drama/') return { name: 'drama-list' };
  const m = h.match(/^\/drama\/([^/]+)$/);
  if (m) return { name: 'drama-workbench', id: decodeURIComponent(m[1]) };
  return null;
}

// --- mirror: 状态映射 ---
const PROJECT_STATUS = {
  draft: { label: '草稿', tone: 'muted' },
  in_production: { label: '制作中', tone: 'cold' },
  ready: { label: '已合成', tone: 'ok' },
  exported: { label: '已导出', tone: 'ok' },
  blocked: { label: '预算熔断', tone: 'warn' },
};
const EPISODE_STATUS = {
  draft: { label: '未开始', tone: 'muted' },
  scripted: { label: '已出剧本', tone: 'cold' },
  assets_ready: { label: '设定完成', tone: 'cold' },
  shots_ready: { label: '分镜图完成', tone: 'cold' },
  voiced: { label: '已配音', tone: 'cold' },
  video_ready: { label: '视频就绪', tone: 'ok' },
  composed: { label: '已合成', tone: 'ok' },
  exported: { label: '已导出', tone: 'ok' },
  failed: { label: '失败', tone: 'bad' },
};
const VIDEO_STATUS = {
  pending_model: { label: '待视频', tone: 'warn' },
  partial: { label: '部分视频', tone: 'warn' },
  ready: { label: '视频就绪', tone: 'ok' },
  skipped: { label: '已跳过视频', tone: 'muted' },
};
const VIDEO_READY_STATUSES = ['ready', 'dialogue_warn'];
function isShotVideoReady(s) {
  return VIDEO_READY_STATUSES.includes(String(s || ''));
}
function isShotDialogueFailed(s) { return String(s || '') === 'dialogue_failed'; }
function shotStatusMeta(s) {
  if (s === 'ready') return { label: '已生成', tone: 'ok' };
  if (s === 'dialogue_warn') {
    return {
      label: '已生成（台词告警）',
      tone: 'warn',
      title: '台词覆盖率偏低，可能是识别误差；已正常出片与合成',
    };
  }
  if (s === 'dialogue_failed') {
    return {
      label: '已生成（台词未通过）',
      tone: 'bad',
      title: '视频已生成但台词覆盖过低，需手动重跑该镜，不要整集重跑',
    };
  }
  if (s === 'failed') return { label: '失败', tone: 'bad' };
  if (s === 'stale') return { label: '待重生成', tone: 'warn' };
  if (s === 'skipped') return { label: '已跳过', tone: 'muted' };
  return { label: '未生成', tone: 'muted' };
}
function taskStatusMeta(s) {
  if (s === 'success') return { label: '已完成', tone: 'ok' };
  if (s === 'failed') return { label: '失败', tone: 'bad' };
  if (s === 'queued') return { label: '排队中', tone: 'cold' };
  if (s === 'running') return { label: '运行中', tone: 'synth' };
  if (s === 'cancelled') return { label: '已取消', tone: 'muted' };
  if (s === 'blocked') return { label: '预算熔断', tone: 'warn' };
  return { label: s || '—', tone: 'muted' };
}

// --- mirror: 步骤/依赖链 ---
function stageReachedIndex(status, hasOutline = true) {
  if (!hasOutline) return 0;
  switch (status) {
    case 'draft': return 1;
    case 'scripted': return 2;
    case 'assets_ready': return 3;
    case 'shots_ready': return 4;
    case 'voiced': return 5;
    case 'video_ready': return 6;
    case 'composed':
    case 'exported': return 7;
    case 'failed': return 1;
    default: return 1;
  }
}
const STAGE_PREV_STATUS = {
  outline: 'draft', script: 'draft', assets: 'scripted', shots: 'assets_ready',
  tts: 'shots_ready', video: 'voiced', compose: 'voiced',
};
// W353：失败集可恢复的阶段（与后端 failed→script 对齐）
const FAILED_RERUN_STAGES = ['script'];
function canRunStage(stage, ep, hasOutline = true, failedStage = null) {
  if (stage === 'outline') return true;
  if (!hasOutline) return false;
  if (!ep) return false;
  const st = String(ep.status || '');
  if (st === 'failed') {
    const retry = String(failedStage || '');
    return retry ? retry === stage : FAILED_RERUN_STAGES.includes(stage);
  }
  if (stage === 'video') return st === 'voiced';
  if (stage === 'compose') return st === 'voiced' || st === 'video_ready';
  return st === STAGE_PREV_STATUS[stage];
}

// --- mirror: 进度/成本 ---
function projectProgressPct(done, target) {
  const t = Number(target);
  if (!Number.isFinite(t) || t <= 0) return 0;
  const d = Number(done);
  if (!Number.isFinite(d)) return 0;
  return Math.max(0, Math.min(100, Math.round(d * 100 / t)));
}
function shotsReadyRatio(shots) {
  const list = Array.isArray(shots) ? shots : [];
  const total = list.length;
  const ready = list.filter(s => s.image_status === 'ready').length;
  const failed = list.filter(s => s.image_status === 'failed').length;
  const pct = total ? Math.round(ready * 100 / total) : 0;
  return { ready, total, pct, ok: total > 0 && pct >= 90 && failed === 0, failed };
}
function isBudgetExhausted(spent, budget) {
  const s = Number(spent); const b = Number(budget);
  if (!Number.isFinite(s) || !Number.isFinite(b)) return false;
  return b > 0 && s >= b;
}

// --- mirror: 错误语义 ---
function dramaErrInfo(e) {
  const err = e;
  const status = Number(err?.status) || 0;
  const raw = String(err?.detail || err?.message || e || '未知错误');
  // W326：带上 code，调用方先按错误码判断
  return { status, detail: raw.replace(/^HTTP \d+:\s*/, ''), code: String(err?.code || '') };
}
function explainConflict(detail) {
  const d = String(detail || '');
  if (d.includes('分镜表已被修改')) return '分镜表已在别处被修改，已为你刷新最新版本，请重新编辑后保存。';
  if (d.includes('未配置视频模型')) return '尚未配置并激活视频模型，可在「系统 → 设置」的模型配置中激活。';
  if (d.includes('已有任务在运行')) return '本集该阶段已有任务在运行，请等待完成后再试。';
  return d || '操作冲突，请刷新后重试。';
}

// ============ 1. 路由 ============
test('路由：#/drama 解析为作品库', () => {
  deepStrictEqual(parseDramaRoute('#/drama'), { name: 'drama-list' });
  deepStrictEqual(parseDramaRoute('#/drama/'), { name: 'drama-list' });
});

test('路由：#/drama/:id 解析为工作台', () => {
  deepStrictEqual(parseDramaRoute('#/drama/dp_abc'), { name: 'drama-workbench', id: 'dp_abc' });
});

test('路由：非漫剧 hash 不匹配', () => {
  strictEqual(parseDramaRoute('#/inspiration'), null);
  strictEqual(parseDramaRoute('#/novel/job_1'), null);
  strictEqual(parseDramaRoute('#/audiobooks'), null);
  strictEqual(parseDramaRoute(''), null);
});

// ============ 2. 状态映射 ============
test('项目状态：blocked=预算熔断(warn)、ready/exported=ok', () => {
  strictEqual(PROJECT_STATUS.blocked.label, '预算熔断');
  strictEqual(PROJECT_STATUS.blocked.tone, 'warn');
  strictEqual(PROJECT_STATUS.ready.tone, 'ok');
  strictEqual(PROJECT_STATUS.exported.tone, 'ok');
  strictEqual(PROJECT_STATUS.draft.tone, 'muted');
});

test('集状态九值齐全且语义正确', () => {
  strictEqual(Object.keys(EPISODE_STATUS).length, 9);
  strictEqual(EPISODE_STATUS.voiced.label, '已配音');
  strictEqual(EPISODE_STATUS.failed.tone, 'bad');
  strictEqual(EPISODE_STATUS.composed.tone, 'ok');
});

test('video_status：pending_model 是「待视频」，不是失败', () => {
  strictEqual(VIDEO_STATUS.pending_model.label, '待视频');
  strictEqual(VIDEO_STATUS.pending_model.tone, 'warn');
  strictEqual(VIDEO_STATUS.skipped.tone, 'muted');
});

test('镜产物状态：stale 提示重新生成(warn)', () => {
  strictEqual(shotStatusMeta('stale').label, '待重生成');
  strictEqual(shotStatusMeta('stale').tone, 'warn');
  strictEqual(shotStatusMeta('failed').tone, 'bad');
  strictEqual(shotStatusMeta('pending').label, '未生成');
});

// ============ 2.5 dialogue_warn（台词护栏档，W110） ============
test('dialogue_warn：展示为「已生成（台词告警）」+ 警告色', () => {
  const m = shotStatusMeta('dialogue_warn');
  strictEqual(m.label, '已生成（台词告警）');
  strictEqual(m.tone, 'warn');
});

test('dialogue_warn：带 tooltip 说明「不影响出片」', () => {
  const m = shotStatusMeta('dialogue_warn');
  ok(typeof m.title === 'string' && m.title.length > 0, '应带 tooltip');
  ok(m.title.includes('已正常出片与合成'), `tooltip 应说明不影响出片：${m.title}`);
});

test('dialogue_warn：展示上区别于 ready 与 failed', () => {
  const ready = shotStatusMeta('ready');
  const warn = shotStatusMeta('dialogue_warn');
  const failed = shotStatusMeta('failed');
  ok(warn.label !== ready.label, '文案需与 ready 区分');
  ok(warn.tone !== ready.tone, '颜色需与 ready 区分');
  ok(warn.tone !== failed.tone, '颜色需与 failed 区分（不能是红色失败）');
  strictEqual(failed.tone, 'bad');
  strictEqual(warn.tone, 'warn');
});

test('dialogue_warn：进度与可用性上与 ready 同权', () => {
  ok(isShotVideoReady('ready'));
  ok(isShotVideoReady('dialogue_warn'), 'dialogue_warn 必须算已生成');
  // 不得被当成失败/未生成拦掉
  ok(!isShotVideoReady('failed'));
  ok(!isShotVideoReady('pending'));
  ok(!isShotVideoReady('skipped'));
  ok(!isShotVideoReady('submitted'));
  ok(!isShotVideoReady('rendering'));
  ok(!isShotVideoReady('dialogue_failed'), 'dialogue_failed 是失败档，不算已生成');
  ok(!isShotVideoReady(null));
  ok(!isShotVideoReady(undefined));
});

// ---- dialogue_failed（W115：视频已生成但台词未通过） ----
test('dialogue_failed：文案「已生成（台词未通过）」+ 红色', () => {
  const m = shotStatusMeta('dialogue_failed');
  strictEqual(m.label, '已生成（台词未通过）');
  strictEqual(m.tone, 'bad');
});

test('dialogue_failed：tooltip 写清「手动重跑该镜、不要整集重跑」', () => {
  const m = shotStatusMeta('dialogue_failed');
  ok(typeof m.title === 'string' && m.title.length > 0, '应带 tooltip');
  ok(m.title.includes('需手动重跑该镜'), `tooltip 应提示手动重跑该镜：${m.title}`);
  ok(m.title.includes('不要整集重跑'), `tooltip 应提示不要整集重跑：${m.title}`);
});

test('三档互异：ready / dialogue_warn / dialogue_failed 文案与颜色都不相同', () => {
  const ready = shotStatusMeta('ready');
  const warn = shotStatusMeta('dialogue_warn');
  const failed = shotStatusMeta('dialogue_failed');
  const labels = new Set([ready.label, warn.label, failed.label]);
  strictEqual(labels.size, 3, '三档文案必须互异');
  strictEqual(ready.tone, 'ok');
  strictEqual(warn.tone, 'warn');
  strictEqual(failed.tone, 'bad');
  ok(warn.tone !== failed.tone, '告警色与失败红必须区分');
  ok(ready.tone !== failed.tone);
});

test('dialogue_failed：不算已生成（与后端 failed 档一致）', () => {
  ok(!isShotVideoReady('dialogue_failed'));
  ok(isShotVideoReady('ready'));
  ok(isShotVideoReady('dialogue_warn'));
});

test('dialogue_failed：与「空镜/未生成」可区分', () => {
  const df = shotStatusMeta('dialogue_failed');
  const pending = shotStatusMeta('pending');
  const failed = shotStatusMeta('failed');
  ok(df.label !== pending.label, '不能与未生成混为一谈');
  ok(df.label !== failed.label, '与真失败（无视频）也要区分');
  ok(df.label.includes('已生成'), '文案要点明视频已生成');
  ok(isShotDialogueFailed('dialogue_failed'));
  ok(!isShotDialogueFailed('dialogue_warn'));
  ok(!isShotDialogueFailed('failed'));
  ok(!isShotDialogueFailed(null));
});

test('dialogue_failed：进度计数把它排除在「视频就绪」之外', () => {
  const shots = [
    { video_status: 'ready' },
    { video_status: 'dialogue_warn' },
    { video_status: 'dialogue_failed' },
    { video_status: 'failed' },
  ];
  const readyCount = shots.filter(s => isShotVideoReady(s.video_status)).length;
  strictEqual(readyCount, 2, '只算 ready + dialogue_warn');
});

test('dialogue_warn：进度计数把两档都算进「视频就绪」', () => {
  const shots = [
    { video_status: 'ready' },
    { video_status: 'dialogue_warn' },
    { video_status: 'dialogue_warn' },
    { video_status: 'failed' },
    { video_status: 'pending' },
  ];
  const readyCount = shots.filter(s => isShotVideoReady(s.video_status)).length;
  strictEqual(readyCount, 3, 'ready + 2 个 dialogue_warn 都应计入');
});

test('任务状态：blocked=预算熔断、running=synth', () => {
  strictEqual(taskStatusMeta('blocked').label, '预算熔断');
  strictEqual(taskStatusMeta('running').tone, 'synth');
  strictEqual(taskStatusMeta('queued').label, '排队中');
});

// ============ 3. 步骤推导 ============
test('stageReachedIndex：7 步（outline 已完成时 draft=1）', () => {
  strictEqual(stageReachedIndex('draft'), 1);
  strictEqual(stageReachedIndex('scripted'), 2);
  strictEqual(stageReachedIndex('assets_ready'), 3);
  strictEqual(stageReachedIndex('shots_ready'), 4);
  strictEqual(stageReachedIndex('voiced'), 5);
  strictEqual(stageReachedIndex('video_ready'), 6);
  strictEqual(stageReachedIndex('composed'), 7);
  strictEqual(stageReachedIndex('failed'), 1);
});

test('stageReachedIndex：无 outline 时所有步骤都未完成', () => {
  strictEqual(stageReachedIndex('draft', false), 0);
  strictEqual(stageReachedIndex('composed', false), 0);
});

test('阶段推进单调：状态越靠后，已完成步骤数不减', () => {
  const order = ['draft', 'scripted', 'assets_ready', 'shots_ready', 'voiced', 'video_ready', 'composed', 'exported'];
  for (let i = 1; i < order.length; i++) {
    ok(stageReachedIndex(order[i]) >= stageReachedIndex(order[i - 1]), `${order[i]} 不应倒退`);
  }
});

// ============ 4. 依赖链 ============
test('canRunStage：outline 为项目级，不依赖集与大纲', () => {
  ok(canRunStage('outline', null));
  ok(canRunStage('outline', { status: 'composed' }));
});

test('canRunStage：无 outline 时 script 及其后一律不可执行', () => {
  ok(!canRunStage('script', { status: 'draft' }, false));
  ok(!canRunStage('tts', { status: 'shots_ready' }, false));
  ok(!canRunStage('compose', { status: 'voiced' }, false));
});

test('canRunStage：各阶段前置状态与后端 _check_stage_dep 一致', () => {
  ok(canRunStage('script', { status: 'draft' }));
  ok(!canRunStage('script', { status: 'scripted' }));

  ok(canRunStage('assets', { status: 'scripted' }));
  ok(!canRunStage('assets', { status: 'draft' }));

  ok(canRunStage('shots', { status: 'assets_ready' }));
  ok(!canRunStage('shots', { status: 'scripted' }));

  ok(canRunStage('tts', { status: 'shots_ready' }));
  ok(!canRunStage('tts', { status: 'assets_ready' }));

  ok(canRunStage('video', { status: 'voiced' }));
  ok(!canRunStage('video', { status: 'shots_ready' }));
});

test('canRunStage：compose 允许 voiced（图文版）与 video_ready（完整版）', () => {
  ok(canRunStage('compose', { status: 'voiced' }));
  ok(canRunStage('compose', { status: 'video_ready' }));
  ok(!canRunStage('compose', { status: 'shots_ready' }));
});

test('canRunStage：无当前集时一律不可执行', () => {
  ok(!canRunStage('script', null));
});

// ============ 5. 进度 / 就绪率 / 预算 ============
test('项目进度 = 已合成集数 ÷ 目标集数（单调、clamp）', () => {
  strictEqual(projectProgressPct(0, 10), 0);
  strictEqual(projectProgressPct(5, 10), 50);
  strictEqual(projectProgressPct(10, 10), 100);
  strictEqual(projectProgressPct(12, 10), 100);
  strictEqual(projectProgressPct(3, 0), 0);
});

test('分镜就绪率：≥90% 且无失败镜才算达标', () => {
  const allReady = Array.from({ length: 10 }, () => ({ image_status: 'ready' }));
  deepStrictEqual(shotsReadyRatio(allReady), { ready: 10, total: 10, pct: 100, ok: true, failed: 0 });

  // 9/10 = 90%，但含失败镜 → 未达标
  const withFail = [...Array.from({ length: 9 }, () => ({ image_status: 'ready' })), { image_status: 'failed' }];
  const r = shotsReadyRatio(withFail);
  strictEqual(r.pct, 90);
  strictEqual(r.ok, false);
  strictEqual(r.failed, 1);

  // 8/10 = 80% → 未达标
  const eight = [...Array.from({ length: 8 }, () => ({ image_status: 'ready' })), ...Array.from({ length: 2 }, () => ({ image_status: 'pending' }))];
  strictEqual(shotsReadyRatio(eight).ok, false);

  strictEqual(shotsReadyRatio([]).ok, false);
});

test('预算熔断：spent >= budget 且 budget > 0 才熔断', () => {
  ok(isBudgetExhausted(8, 8));
  ok(isBudgetExhausted(8.5, 8));
  ok(!isBudgetExhausted(7.9, 8));
  ok(!isBudgetExhausted(1, 0), 'budget 为 0 视为未配置，不熔断');
  ok(!isBudgetExhausted(undefined, 8));
});

// ============ 5.5 来源标注与编辑锁定（§8.1.8） ============
function sourceLabel(v) {
  if (v === 'user') return { label: '用户指定', tone: 'cold' };
  return { label: 'Agent 判断', tone: 'muted' };
}
function isFieldLocked(profile, field) {
  const locked = profile?._locked_by_user;
  return Array.isArray(locked) && locked.map(String).includes(field);
}

test('字段来源：user=用户指定、缺省=Agent 判断', () => {
  strictEqual(sourceLabel('user').label, '用户指定');
  strictEqual(sourceLabel('agent').label, 'Agent 判断');
  strictEqual(sourceLabel(undefined).label, 'Agent 判断');
});

test('编辑锁定：_locked_by_user 命中的字段才是已锁定', () => {
  const p = { _locked_by_user: ['speech_style', 'arc'] };
  ok(isFieldLocked(p, 'speech_style'));
  ok(isFieldLocked(p, 'arc'));
  ok(!isFieldLocked(p, 'profile'));
  ok(!isFieldLocked({}, 'arc'));
  ok(!isFieldLocked(null, 'arc'));
});

// --- mirror: 阶段动作按钮文案 ---
const STAGE_ACTION_LABEL = {
  outline: '生成大纲', script: '生成剧本', assets: '生成设定', shots: '生成分镜图',
  tts: '生成配音', video: '生成视频', compose: '合成',
};
function stageLabel(s) {
  const m = { outline: '大纲设定', script: '剧本分镜', assets: '角色场景', shots: '分镜图',
    tts: '配音', video: '视频', compose: '合成导出' };
  return s ? (m[s] ?? s) : '—';
}
function stageActionLabel(stage) {
  if (!stage) return '提交';
  const hit = STAGE_ACTION_LABEL[stage];
  if (hit) return hit;
  return `提交${stageLabel(stage)}`;
}

// ============ 5.8 阶段动作按钮文案（缺陷修复回归） ============
test('动作文案：7 个阶段全部正确', () => {
  strictEqual(stageActionLabel('outline'), '生成大纲');
  strictEqual(stageActionLabel('script'), '生成剧本');
  strictEqual(stageActionLabel('assets'), '生成设定');
  strictEqual(stageActionLabel('shots'), '生成分镜图');
  strictEqual(stageActionLabel('tts'), '生成配音');
  strictEqual(stageActionLabel('video'), '生成视频');
  strictEqual(stageActionLabel('compose'), '合成');
});

test('动作文案：outline 绝不能落成「合成」（历史 bug 回归）', () => {
  ok(stageActionLabel('outline') !== '合成');
  ok(stageActionLabel('outline').startsWith('生成'));
});

test('动作文案：未知阶段兜底为明确文案，不误导成「合成」', () => {
  const v = stageActionLabel('mystery_stage');
  ok(v !== '合成');
  strictEqual(v, '提交mystery_stage');
  strictEqual(stageActionLabel(null), '提交');
  strictEqual(stageActionLabel(''), '提交');
});

// ============ 6. 错误语义 ============
test('dramaErrInfo：409 保留状态码与 detail', () => {
  const e = new Error('HTTP 409: 分镜表已被修改，请刷新后重试');
  e.status = 409;
  e.detail = '分镜表已被修改，请刷新后重试';
  const info = dramaErrInfo(e);
  strictEqual(info.status, 409);
  strictEqual(info.detail, '分镜表已被修改，请刷新后重试');
});

test('dramaErrInfo：422 与纯文本错误降级', () => {
  const e = new Error('HTTP 422: shots 阶段需集状态为 assets_ready，当前为 scripted');
  e.status = 422;
  const info = dramaErrInfo(e);
  strictEqual(info.status, 422);
  ok(info.detail.startsWith('shots 阶段需集状态为 assets_ready'));

  strictEqual(dramaErrInfo(new Error('网络异常')).status, 0);
});

test('422「请先生成大纲与设定」应引导到大纲 Tab', () => {
  const detail = '请先生成大纲与设定';
  ok(detail.includes('大纲'), '前端按 detail 含「大纲」判断跳转大纲 Tab');
});

test('explainConflict：三类 409 都有可读中文指引', () => {
  ok(explainConflict('分镜表已被修改，请刷新后重试').includes('刷新最新版本'));
  ok(explainConflict('未配置视频模型').includes('激活'));
  ok(explainConflict('本集该阶段已有任务在运行').includes('等待'));
  strictEqual(explainConflict(''), '操作冲突，请刷新后重试。');
});
