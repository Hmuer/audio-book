/**
 * 出图候选与 blocked 放行纯逻辑回归（P5 前端）。
 * 纯 node：`node --test tests/drama-qa-candidates.test.mjs`
 * 逻辑与 frontend/src/lib/drama.ts 同源（内联镜像）。
 */
import { deepStrictEqual, strictEqual } from 'node:assert';
import { test } from 'node:test';

const BLOCKED_REASON_LABEL = {
  qa_retry_exhausted: '单镜重试次数用尽',
  episode_retry_exhausted: '整集重试次数用尽',
  image_qa_spec_failed: '图像规格自检未通过',
  qa_failed_manual: '质检判定需人工处理',
};

function parseBlockedReason(error) {
  const raw = typeof error === 'string' ? error.trim() : '';
  if (!raw) return null;
  const idx = raw.indexOf(':');
  const code = idx > 0 ? raw.slice(0, idx).trim() : '';
  if (!code || !BLOCKED_REASON_LABEL[code]) return null;
  return { code, label: BLOCKED_REASON_LABEL[code], detail: raw.slice(idx + 1).trim() };
}

function isBlockedShot(shot) { return String((shot || {}).image_status || '') === 'blocked'; }

function toNum(v, d = 0) { const n = Number(v); return Number.isFinite(n) ? n : d; }

function parseCandidates(raw) {
  const r = raw || {};
  const limits = (r.limits && typeof r.limits === 'object') ? r.limits : {};
  const arr = Array.isArray(r.candidates) ? r.candidates : [];
  const items = arr.map((c) => {
    const id = toNum(c?.id, -1);
    if (id < 0) return null;
    const issues = Array.isArray(c?.qa_issues)
      ? c.qa_issues.map(x => (typeof x === 'string' ? x : String(x?.msg || x?.code || ''))).filter(Boolean)
      : [];
    return {
      id, attempt: toNum(c?.attempt, 0), status: String(c?.status || ''),
      qaStatus: String(c?.qa_status || ''), issues,
      createdAt: String(c?.created_at || ''), selectedAt: String(c?.selected_at || ''),
      previewUrl: typeof c?.preview_url === 'string' ? c.preview_url : '',
      hasFile: !!(c?.path && String(c.path).trim()),
    };
  }).filter(Boolean).sort((a, b) => a.attempt - b.attempt);
  return {
    shotId: toNum(r.shot_id, -1), imageStatus: String(r.image_status || ''),
    imageAttempt: toNum(r.image_attempt, 0),
    episodeRetryCount: toNum(r.episode_quality_retry_count, 0),
    perShotLimit: toNum(limits.per_shot, 0), perEpisodeLimit: toNum(limits.per_episode, 0),
    multiCharacter: !!limits.multi_character, error: String(r.error || ''),
    actions: Array.isArray(r.actions) ? r.actions.map(String) : [], items,
  };
}

function retryProgress(used, limit) {
  const u = toNum(used, 0); const l = toNum(limit, 0);
  if (l <= 0) return { text: `${u}`, over: false, known: false };
  return { text: `${u}/${l}`, over: u >= l, known: true };
}

function defaultCandidateId(items) {
  if (!items.length) return null;
  const selected = items.find(c => c.status === 'selected');
  if (selected) return selected.id;
  const okCand = [...items].reverse().find(c => c.qaStatus === 'pass' || c.qaStatus === 'ok');
  return (okCand || items[items.length - 1]).id;
}

// ---------- blocked 原因 ----------
test('blocked 原因：四类原因码都有文案', () => {
  for (const [code, label] of Object.entries(BLOCKED_REASON_LABEL)) {
    const r = parseBlockedReason(`${code}: 细节说明`);
    strictEqual(r.code, code);
    strictEqual(r.label, label);
    strictEqual(r.detail, '细节说明');
  }
});

test('blocked 原因：非 blocked 错误不误判', () => {
  strictEqual(parseBlockedReason('生成前自检未通过：xxx'), null);
  strictEqual(parseBlockedReason('some_error: x'), null, '未知原因码不臆测');
  strictEqual(parseBlockedReason(''), null);
  strictEqual(parseBlockedReason(null), null);
  strictEqual(parseBlockedReason(undefined), null);
});

test('blocked 原因：没有冒号时整串当 code，未知则返回 null', () => {
  strictEqual(parseBlockedReason('qa_retry_exhausted'), null, '无冒号不认（后端固定写 code: detail）');
});

test('isBlockedShot：只认 image_status === blocked', () => {
  strictEqual(isBlockedShot({ image_status: 'blocked' }), true);
  for (const s of ['ready', 'pending', 'failed', 'stale', '']) {
    strictEqual(isBlockedShot({ image_status: s }), false, s);
  }
  strictEqual(isBlockedShot(null), false);
});

// ---------- 候选解析 ----------
test('候选解析：按 attempt 升序，字段齐全', () => {
  const v = parseCandidates({
    shot_id: 101, image_status: 'blocked', image_attempt: 3,
    episode_quality_retry_count: 5,
    limits: { per_shot: 3, per_episode: 12, multi_character: false },
    error: 'qa_retry_exhausted: IQ5',
    actions: ['select_candidate', 'manual_regenerate', 'unblock'],
    candidates: [
      { id: 9003, attempt: 3, status: 'superseded', path: '/a3.png', qa_status: 'pass', qa_issues: [], created_at: '2026-12-15 21:10:00' },
      { id: 9001, attempt: 1, status: 'superseded', path: '/a1.png', qa_status: 'fail', qa_issues: [{ msg: '同图复用' }], created_at: '2026-12-15 21:00:00' },
    ],
  });
  strictEqual(v.shotId, 101);
  strictEqual(v.imageAttempt, 3);
  strictEqual(v.episodeRetryCount, 5);
  strictEqual(v.perShotLimit, 3);
  strictEqual(v.perEpisodeLimit, 12);
  deepStrictEqual(v.items.map(c => c.attempt), [1, 3], '按 attempt 升序');
  strictEqual(v.items[0].issues[0], '同图复用', '对象型 issue 取 msg');
  strictEqual(v.items[0].hasFile, true);
  strictEqual(v.items[0].previewUrl, '', '后端没给 preview_url 就不编造');
  deepStrictEqual(v.actions, ['select_candidate', 'manual_regenerate', 'unblock']);
});

test('候选解析：脏数据与缺字段容错', () => {
  const v = parseCandidates({ candidates: [{ id: 'x' }, { attempt: 2 }, null, { id: 5, attempt: 2 }] });
  strictEqual(v.items.length, 1, '无有效 id 的丢弃');
  strictEqual(v.items[0].id, 5);
  strictEqual(v.items[0].hasFile, false, '缺 path 视为无可用文件');
  strictEqual(v.perShotLimit, 0);
  strictEqual(parseCandidates(null).items.length, 0);
  strictEqual(parseCandidates({}).items.length, 0);
});

test('默认选中：优先已 selected，其次最新成功版，否则最新一版', () => {
  const base = [
    { id: 1, attempt: 1, status: 'superseded', qaStatus: 'fail' },
    { id: 2, attempt: 2, status: 'superseded', qaStatus: 'pass' },
    { id: 3, attempt: 3, status: 'superseded', qaStatus: 'fail' },
  ];
  strictEqual(defaultCandidateId(base), 2, '最新成功版');
  strictEqual(defaultCandidateId([...base, { id: 4, attempt: 4, status: 'selected', qaStatus: 'fail' }]), 4, '已选定的优先');
  strictEqual(defaultCandidateId([{ id: 9, attempt: 1, status: 'superseded', qaStatus: 'fail' }]), 9, '无成功版取最新一版');
  strictEqual(defaultCandidateId([]), null);
});

// ---------- 重试进度 ----------
test('重试进度：已用/上限，超限标记，缺上限只显示已用', () => {
  deepStrictEqual(retryProgress(2, 3), { text: '2/3', over: false, known: true });
  deepStrictEqual(retryProgress(3, 3), { text: '3/3', over: true, known: true });
  deepStrictEqual(retryProgress(5, 12), { text: '5/12', over: false, known: true });
  deepStrictEqual(retryProgress(2, 0), { text: '2', over: false, known: false });
  deepStrictEqual(retryProgress(undefined, undefined), { text: '0', over: false, known: false });
});
