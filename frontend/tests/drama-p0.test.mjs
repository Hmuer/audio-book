/**
 * P0 前端最小集纯逻辑回归：分镜行镜头语言 chip + 全季总览投影。
 * 纯 node：`node --test tests/drama-p0.test.mjs`
 *
 * 逻辑与 frontend/src/lib/drama.ts 同源（plain node 不能 import TS，内联镜像）。
 * 重点：字段可能不存在 → 一律 unknown，不编造、不用旧字段臆测。
 */
import { deepStrictEqual, ok, strictEqual } from 'node:assert';
import { test } from 'node:test';

const UNKNOWN_LABEL = '未知';
const SHOT_SIZE_ORDER = ['特写', '近景', '中景', '全景', '远景'];
const STAGING_MODE_LABEL = {
  over_shoulder: '过肩', side_profile: '侧身', single: '单人',
  action: '动作', narration: '叙述',
};
const EYELINE_DIRECTION_LABEL = {
  screen_left: { arrow: '←', text: '画左' },
  screen_right: { arrow: '→', text: '画右' },
  offscreen_left: { arrow: '←', text: '画外左' },
  offscreen_right: { arrow: '→', text: '画外右' },
  action_target: { arrow: '↗', text: '动作目标' },
  camera: { arrow: '◎', text: '看镜头' },
  none: { arrow: '·', text: '无' },
};
const CAMERA_CONTACT_LABEL = {
  intent_pov: 'POV', intent_fourth_wall: '第四墙', hitl_override: '人工保留',
};

function pickStr(v) { return typeof v === 'string' ? v.trim() : ''; }

function shotLanguageChips(shot) {
  const s = shot || {};
  const staging = (s.staging && typeof s.staging === 'object') ? s.staging : {};
  const eyeline = (s.eyeline && typeof s.eyeline === 'object') ? s.eyeline : {};
  const size = pickStr(s.shot_size);
  const sizeOrder = size ? SHOT_SIZE_ORDER.indexOf(size) : -1;
  const mode = pickStr(staging.mode);
  const dirKey = pickStr(eyeline.direction);
  const dir = dirKey ? EYELINE_DIRECTION_LABEL[dirKey] : undefined;
  const contact = pickStr(eyeline.cameraContact);
  const contactLabel = contact ? CAMERA_CONTACT_LABEL[contact] : undefined;
  const chips = [
    { key: 'shot_size', dim: '景别', value: size || UNKNOWN_LABEL, arrow: '', unknown: !size, sizeOrder: sizeOrder >= 0 ? sizeOrder : null, emphasis: false },
    { key: 'staging', dim: '站位', value: (mode && STAGING_MODE_LABEL[mode]) || UNKNOWN_LABEL, arrow: '', unknown: !mode || !STAGING_MODE_LABEL[mode], sizeOrder: null, emphasis: false },
    { key: 'eyeline', dim: '视线', value: dir ? dir.text : UNKNOWN_LABEL, arrow: dir ? dir.arrow : '', unknown: !dir, sizeOrder: null, emphasis: false },
  ];
  if (contactLabel) {
    chips.push({ key: 'contact', dim: '接触', value: contactLabel, arrow: '', unknown: false, sizeOrder: null, emphasis: true });
  }
  return chips;
}

const TEXT_STATE_LABEL = {
  not_started: '未开始', queued: '排队中', running: '生成中', ready: '已就绪',
  degraded: '降级', failed: '失败', paused: '已暂停',
};
const MEDIA_STATE_LABEL = {
  not_started: '未开始', assets_running: '设定生成中', shots_running: '分镜图生成中',
  video_running: '视频生成中', ready: '视频就绪', partial: '部分完成',
  failed: '失败', composed: '已合成', blocked: '被拦截',
};
const OVERVIEW_STAGE_LABEL = {
  outline: '总纲', volume_outline: '卷纲', episode_outline: '集纲', script: '剧本', shots: '分镜',
  assets: '设定', tts: '配音', video: '视频', compose: '合成',
};
function labelOf(map, raw) { if (!raw) return UNKNOWN_LABEL; return map[raw] || raw; }

function overviewRow(ep) {
  const e = ep || {};
  const textState = pickStr(e.text_state);
  const mediaState = pickStr(e.media_state);
  const currentStage = pickStr(e.current_stage);
  const f = (e.failure && typeof e.failure === 'object') ? e.failure : null;
  const c = (e.cursor && typeof e.cursor === 'object') ? e.cursor : null;
  const ratio = e.comparable_ratio;
  const num = Number(e.episode_number);
  const stalled = pickStr(e.stalled_at_episode);
  const epError = pickStr(e.error);
  const failed = String(e.status || '') === 'failed';
  // W360：failed 集以集级 error 为准；非失败集只有停点指向本集才认季级 failure
  const ownFailure = failed && epError
    ? { phase: f ? pickStr(f.phase) : '', reason: epError, since: f ? pickStr(f.since) : '' }
    : (f && (!stalled || stalled === String(e.id || '')) ? f : null);
  return {
    id: String(e.id || ''), idx: Number(e.idx) || 0,
    episodeNumber: Number.isFinite(num) && num > 0 ? num : (Number(e.idx) || 0),
    title: pickStr(e.title),
    status: pickStr(e.status),
    failed,
    error: epError,
    textState, mediaState, currentStage,
    textLabel: labelOf(TEXT_STATE_LABEL, textState),
    mediaLabel: labelOf(MEDIA_STATE_LABEL, mediaState),
    stageLabel: labelOf(OVERVIEW_STAGE_LABEL, currentStage),
    failure: ownFailure
      ? { phase: pickStr(ownFailure.phase), reason: pickStr(ownFailure.reason), since: pickStr(ownFailure.since) }
      : null,
    stalledAtEpisodeId: stalled,
    cursor: c ? {
      phase: pickStr(c.phase),
      volumeIndex: (typeof c.volume_index === 'number' && Number.isFinite(c.volume_index)) ? c.volume_index : null,
      episodeId: pickStr(c.episode_id), taskId: pickStr(c.task_id), updatedAt: pickStr(c.updated_at),
    } : null,
    comparableRatio: (typeof ratio === 'number' && Number.isFinite(ratio)) ? ratio : null,
    pendingContract: !textState || !mediaState,
  };
}

function overviewCursor(rows, resolveEpisode) {
  const hit = rows.find(r => r.cursor);
  if (!hit || !hit.cursor) return { volume: UNKNOWN_LABEL, episode: UNKNOWN_LABEL, phase: UNKNOWN_LABEL };
  const c = hit.cursor;
  return {
    phase: c.phase ? labelOf(OVERVIEW_STAGE_LABEL, c.phase) : UNKNOWN_LABEL,
    volume: c.volumeIndex ? `第 ${c.volumeIndex} 卷` : UNKNOWN_LABEL,
    episode: c.episodeId ? (resolveEpisode ? resolveEpisode(c.episodeId) : c.episodeId) : UNKNOWN_LABEL,
  };
}

// ============ 1. 镜头语言 chip ============
test('chip：完整数据时 4 个 chip 齐全且取值正确', () => {
  const chips = shotLanguageChips({
    shot_size: '中景',
    staging: { mode: 'side_profile', focusAssetId: 1, participants: [] },
    eyeline: { direction: 'offscreen_left', cameraContact: 'intent_pov' },
  });
  strictEqual(chips.length, 4);
  deepStrictEqual(chips.map(c => c.key), ['shot_size', 'staging', 'eyeline', 'contact']);
  strictEqual(chips[0].value, '中景');
  strictEqual(chips[0].sizeOrder, 2);
  strictEqual(chips[1].value, '侧身');
  strictEqual(chips[2].value, '画外左');
  strictEqual(chips[2].arrow, '←');
  strictEqual(chips[3].value, 'POV');
  strictEqual(chips[3].emphasis, true);
  ok(chips.every(c => c.unknown === false), '有值时不应标记未知');
});

test('chip：镜头接触默认 forbidden 不渲染（只显示 POV / 第四墙 / 人工保留）', () => {
  const base = { shot_size: '近景', staging: { mode: 'single' }, eyeline: { direction: 'screen_right' } };
  strictEqual(shotLanguageChips({ ...base, eyeline: { ...base.eyeline, cameraContact: 'forbidden' } }).length, 3);
  strictEqual(shotLanguageChips(base).length, 3, '缺 cameraContact 同样不渲染');
  for (const [k, label] of [['intent_pov', 'POV'], ['intent_fourth_wall', '第四墙'], ['hitl_override', '人工保留']]) {
    const chips = shotLanguageChips({ ...base, eyeline: { ...base.eyeline, cameraContact: k } });
    strictEqual(chips.length, 4);
    strictEqual(chips[3].value, label);
  }
});

test('chip：缺值一律「未知」，不编造默认值', () => {
  const chips = shotLanguageChips({});
  strictEqual(chips.length, 3, '无接触字段时只有 3 个 chip');
  ok(chips.every(c => c.value === UNKNOWN_LABEL && c.unknown === true), JSON.stringify(chips));
  strictEqual(chips[0].sizeOrder, null);

  // 老数据：staging / eyeline 为 {} 或空串
  for (const bad of [{}, '', null, [], 0]) {
    const c = shotLanguageChips({ shot_size: '', staging: bad, eyeline: bad });
    ok(c.every(x => x.unknown), `脏值应全部未知：${JSON.stringify(bad)}`);
  }
  strictEqual(shotLanguageChips(null).length, 3);
  strictEqual(shotLanguageChips(undefined).length, 3);
});

test('chip：未知枚举值不臆测中文，按未知处理', () => {
  const chips = shotLanguageChips({
    shot_size: '超大景',            // 不在 5 档里
    staging: { mode: 'weird_mode' },
    eyeline: { direction: 'weird_dir' },
  });
  strictEqual(chips[0].value, '超大景', '景别是后端中文原值，原样显示');
  strictEqual(chips[0].sizeOrder, null, '不在 5 档内不给深浅序号');
  strictEqual(chips[1].value, UNKNOWN_LABEL);
  strictEqual(chips[2].value, UNKNOWN_LABEL);
});

test('chip：景别 5 档都有深浅序号', () => {
  SHOT_SIZE_ORDER.forEach((size, i) => {
    strictEqual(shotLanguageChips({ shot_size: size })[0].sizeOrder, i);
  });
});

test('chip：只读——纯函数不修改入参', () => {
  const shot = { shot_size: '中景', staging: { mode: 'single' }, eyeline: { direction: 'screen_left' } };
  const before = JSON.stringify(shot);
  shotLanguageChips(shot);
  strictEqual(JSON.stringify(shot), before);
});

// ============ 2. 全季总览投影（契约 §4） ============
test('总览：契约字段齐全时按枚举映射文案', () => {
  const r = overviewRow({
    id: 'ep_3', idx: 1, episode_number: 1, title: '第 1 集',
    text_state: 'ready', media_state: 'video_running', current_stage: 'video',
    stalled_at_episode: 'ep_3',
    failure: { phase: 'video', reason: '台词覆盖过低', since: '2026-12-15T00:00:00' },
    cursor: { phase: 'shots', volume_index: 2, episode_id: 'ep_25', task_id: 't1' },
    comparable_ratio: 0.8,
  });
  strictEqual(r.textLabel, '已就绪');
  strictEqual(r.mediaLabel, '视频生成中');
  strictEqual(r.stageLabel, '视频');
  strictEqual(r.failure.reason, '台词覆盖过低');
  strictEqual(r.stalledAtEpisodeId, 'ep_3');
  strictEqual(r.cursor.volumeIndex, 2);
  strictEqual(r.cursor.episodeId, 'ep_25');
  strictEqual(r.comparableRatio, 0.8);
  strictEqual(r.pendingContract, false);
});

test('总览：text_state 的 degraded / paused / failed 都有专属文案，不只认 ok', () => {
  strictEqual(overviewRow({ text_state: 'degraded' }).textLabel, '降级');
  strictEqual(overviewRow({ text_state: 'paused' }).textLabel, '已暂停');
  strictEqual(overviewRow({ text_state: 'failed' }).textLabel, '失败');
  strictEqual(overviewRow({ text_state: 'queued' }).textLabel, '排队中');
  strictEqual(overviewRow({ text_state: 'running' }).textLabel, '生成中');
  strictEqual(overviewRow({ text_state: 'not_started' }).textLabel, '未开始');
});

test('总览：media_state 九档枚举都有文案', () => {
  for (const [k, label] of Object.entries({
    not_started: '未开始', assets_running: '设定生成中', shots_running: '分镜图生成中',
    video_running: '视频生成中', ready: '视频就绪', partial: '部分完成',
    failed: '失败', composed: '已合成', blocked: '被拦截',
  })) {
    strictEqual(overviewRow({ media_state: k }).mediaLabel, label, `${k} 文案`);
  }
});

test('总览：current_stage 覆盖全季 phase 与媒体 stage', () => {
  for (const [k, label] of Object.entries({
    outline: '总纲', volume_outline: '卷纲', episode_outline: '集纲', script: '剧本', shots: '分镜',
    assets: '设定', tts: '配音', video: '视频', compose: '合成',
  })) {
    strictEqual(overviewRow({ current_stage: k }).stageLabel, label, `${k} 文案`);
  }
});

test('总览：未知枚举原样显示，不吞掉', () => {
  strictEqual(overviewRow({ text_state: 'brand_new_state' }).textLabel, 'brand_new_state');
  strictEqual(overviewRow({ current_stage: 'mystery' }).stageLabel, 'mystery');
});

test('总览：字段不存在时全部 unknown，且不用旧字段臆测', () => {
  const r = overviewRow({
    id: 'ep_1', idx: 1, title: '第 1 集',
    status: 'scripted', text_status: 'scripted', media_status: 'draft',
  });
  strictEqual(r.textLabel, UNKNOWN_LABEL, '不能用 text_status 冒充 text_state');
  strictEqual(r.mediaLabel, UNKNOWN_LABEL, '不能用 media_status 冒充 media_state');
  strictEqual(r.stageLabel, UNKNOWN_LABEL);
  strictEqual(r.failure, null);
  strictEqual(r.cursor, null);
  strictEqual(r.comparableRatio, null);
  strictEqual(r.pendingContract, true);
});

test('总览：episode_number 优先，缺失回退 idx', () => {
  strictEqual(overviewRow({ idx: 3, episode_number: 7 }).episodeNumber, 7);
  strictEqual(overviewRow({ idx: 3 }).episodeNumber, 3);
  strictEqual(overviewRow({ idx: 3, episode_number: null }).episodeNumber, 3);
  strictEqual(overviewRow({ idx: 3, episode_number: 0 }).episodeNumber, 3);
});

test('总览：failure 无值不渲染；failed 集以集级 error 为准（W360）', () => {
  strictEqual(overviewRow({ failure: null }).failure, null);

  const season = { phase: 'video', reason: '台词覆盖过低', since: '2026-12-15T00:00:00' };
  // 非 failed 集：只有停点指向本集才认季级 failure（W344）
  strictEqual(overviewRow({ id: 'ep1', stalled_at_episode: 'ep3', failure: season }).failure, null);
  strictEqual(overviewRow({ id: 'ep3', stalled_at_episode: 'ep3', failure: season }).failure.reason, '台词覆盖过低');

  // W360：failed 集必须用集级 error，即使停点指向别集、季级 failure 是旧串
  const r = overviewRow({
    id: 'ep7', status: 'failed', text_state: 'failed',
    error: 'RuntimeError: 剧本生成失败：PrecheckBlocked: 第7集剧本自检未通过：…',
    stalled_at_episode: 'ep23',
    failure: { phase: null, reason: '第23集旧原因（110 秒）', since: '2026-12-18T20:52:58Z' },
  });
  ok(r.failure.reason.includes('第7集'), '失败原因来自本集 error');
  ok(r.error.includes('第7集'), 'error 透出到行');
  strictEqual(r.failed, true);
});

test('总览：comparable_ratio 可空，0 是合法值不能当缺失', () => {
  strictEqual(overviewRow({ comparable_ratio: 0 }).comparableRatio, 0);
  strictEqual(overviewRow({ comparable_ratio: null }).comparableRatio, null);
  strictEqual(overviewRow({}).comparableRatio, null);
  strictEqual(overviewRow({ comparable_ratio: 'x' }).comparableRatio, null);
});

test('总览：游标条取第一行有游标的集，集号由调用方解析', () => {
  const rows = [
    overviewRow({ idx: 1 }),
    overviewRow({ idx: 2, cursor: { phase: 'script', volume_index: 1, episode_id: 'ep_2' } }),
  ];
  const cur = overviewCursor(rows, id => (id === 'ep_2' ? '第 2 集' : id));
  strictEqual(cur.phase, '剧本');
  strictEqual(cur.volume, '第 1 卷');
  strictEqual(cur.episode, '第 2 集');

  const none = overviewCursor([overviewRow({ idx: 1 })]);
  deepStrictEqual(none, { volume: UNKNOWN_LABEL, episode: UNKNOWN_LABEL, phase: UNKNOWN_LABEL });
});
