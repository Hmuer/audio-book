/**
 * 内容可编辑骨架纯逻辑回归（契约 §A / §B）。
 * 纯 node：`node --test tests/drama-content-editing.test.mjs`
 * 逻辑与 frontend/src/lib/drama.ts 同源（plain node 不能 import TS，内联镜像）。
 */
import { deepStrictEqual, ok, strictEqual } from 'node:assert';
import { test } from 'node:test';

const CONTENT_TYPES = [
  { type: 'project_outline', label: '全局大纲', requiredKeys: ['synopsis', 'selling_points'],
    fields: [
      { key: 'title', label: '标题', kind: 'text', required: false },
      { key: 'synopsis', label: '故事简介', kind: 'longtext', required: true },
      { key: 'selling_points', label: '核心看点', kind: 'lines', required: true },
    ] },
  { type: 'episode_script', label: '剧本', requiredKeys: ['script', 'scenes'],
    fields: [
      { key: 'script', label: '本集元信息', kind: 'json', required: true },
      { key: 'scenes', label: '分场正文', kind: 'json', required: true },
    ] },
  { type: 'shot_prompts', label: '分镜提示词', requiredKeys: ['image_prompt', 'video_prompt'],
    fields: [
      { key: 'image_prompt', label: '分镜图提示词', kind: 'longtext', required: true },
      { key: 'video_prompt', label: '分镜视频提示词', kind: 'longtext', required: true },
    ] },
];
function contentTypeDef(t) { return CONTENT_TYPES.find(x => x.type === t) || null; }

function buildContent(def, values) {
  const content = {};
  for (const f of def.fields) {
    const raw = (values[f.key] ?? '').trim();
    if (f.kind === 'lines') {
      content[f.key] = raw ? raw.split('\n').map(x => x.trim()).filter(Boolean) : [];
    } else if (f.kind === 'json') {
      if (!raw) {
        if (f.required) return { ok: false, error: `「${f.label}」必填` };
        content[f.key] = f.key === 'scenes' ? [] : {};
        continue;
      }
      try { content[f.key] = JSON.parse(raw); }
      catch (e) { return { ok: false, error: `「${f.label}」JSON 解析失败` }; }
    } else {
      content[f.key] = raw;
    }
    if (f.required) {
      const v = content[f.key];
      const empty = v == null || v === '' || (Array.isArray(v) && v.length === 0);
      if (empty) return { ok: false, error: `「${f.label}」必填` };
    }
  }
  return { ok: true, content };
}

function toFormValues(def, content) {
  const c = content || {};
  const out = {};
  for (const f of def.fields) {
    const v = c[f.key];
    if (v == null) out[f.key] = '';
    else if (f.kind === 'lines') out[f.key] = Array.isArray(v) ? v.join('\n') : String(v);
    else if (f.kind === 'json') out[f.key] = typeof v === 'string' ? v : JSON.stringify(v, null, 2);
    else out[f.key] = String(v);
  }
  return out;
}

function normalizeContentError(body) {
  if (!body || typeof body !== 'object') return { code: '', message: '', payload: {} };
  const nested = (body.detail && typeof body.detail === 'object') ? body.detail : null;
  const payload = nested || body;
  const code = String(payload.code || body.code || '');
  const message = String(
    (typeof body.detail === 'string' ? body.detail : '') || payload.detail || payload.message || '',
  );
  return { code, message, payload };
}

function planSaveRetry(body) {
  const { code, message, payload } = normalizeContentError(body);
  if (code === 'CONTENT_LOCKED') return { action: 'locked' };
  if (code === 'CONTENT_VERSION_CONFLICT') {
    const n = Number(payload.current_version);
    return { action: 'conflict', version: Number.isFinite(n) ? n : null };
  }
  if (code === 'CONTENT_VERSION_REQUIRED') return { action: 'need_version' };
  return { action: 'none', message: message || '保存失败' };
}

function staleBadge(v) {
  if (v === true) return { label: '待重生成', determinate: true };
  if (v === false) return { label: '无需重生成', determinate: true };
  return { label: '未知', determinate: false };
}

function parseConflict(body) {
  const { code, message, payload } = normalizeContentError(body);
  if (code !== 'CONTENT_VERSION_CONFLICT' && code !== 'CONTENT_LOCKED') return null;
  const n = Number(payload.current_version);
  return {
    detail: message || '内容已被其他修改更新，请刷新后重试',
    code,
    currentVersion: Number.isFinite(n) ? n : null,
    currentHash: String(payload.current_content_hash || ''),
    currentUpdatedAt: String(payload.current_updated_at || ''),
    etag: String(payload.etag || ''),
  };
}

function parseInvalidation(raw) {
  if (!raw || typeof raw !== 'object') return null;
  const id = Number(raw.id);
  if (!Number.isFinite(id)) return null;
  const eps = Array.isArray(raw.affected_episode_ids) ? raw.affected_episode_ids.map(String) : [];
  const shots = Array.isArray(raw.affected_shot_ids) ? raw.affected_shot_ids.map(String) : [];
  const status = String(raw.status || 'pending');
  return {
    id, status, episodeIds: eps, shotIds: shots,
    options: Array.isArray(raw.options) ? raw.options.map(String) : ['keep_all', 'discard_all', 'discard_selected'],
    episodeCount: eps.length, shotCount: shots.length, pending: status === 'pending',
  };
}

function buildResolveBody(decision, episodeIds, note) {
  const body = { decision };
  if (decision === 'discard_selected') {
    if (!episodeIds.length) return { ok: false, error: '请至少选择一集' };
    body.episode_ids = episodeIds;
  }
  if (note && note.trim()) body.note = note.trim().slice(0, 512);
  return { ok: true, body };
}

function parseVersionItem(raw) {
  if (!raw || typeof raw !== 'object') return null;
  const v = Number(raw.version);
  if (!Number.isFinite(v)) return null;
  const base = Number(raw.base_version);
  return {
    version: v, contentHash: String(raw.content_hash || ''), source: String(raw.source || 'ai'),
    baseVersion: Number.isFinite(base) ? base : null, taskId: String(raw.task_id || ''),
    editNote: String(raw.edit_note || ''), locked: !!raw.locked, createdAt: String(raw.created_at || ''),
  };
}
function parseVersionList(raw) {
  const arr = Array.isArray(raw) ? raw : (Array.isArray(raw?.items) ? raw.items : []);
  const items = arr.map(parseVersionItem).filter(Boolean);
  const total = Number(raw?.total);
  return { items, total: Number.isFinite(total) ? total : items.length };
}
function lastAiWriteAt(items) {
  const ai = items.filter(x => x.source === 'ai');
  if (!ai.length) return '';
  return ai.reduce((a, b) => (a.createdAt >= b.createdAt ? a : b)).createdAt;
}

// ---------- 内容构建 ----------
test('buildContent：lines 拆数组、json 解析、必填校验', () => {
  const def = contentTypeDef('project_outline');
  const r = buildContent(def, { title: ' 除名 ', synopsis: '沈砚被除名。', selling_points: '反套路\n\n打脸快  ' });
  strictEqual(r.ok, true);
  strictEqual(r.content.title, '除名', '文本去首尾空白');
  strictEqual(r.content.synopsis, '沈砚被除名。');
  deepStrictEqual(r.content.selling_points, ['反套路', '打脸快'], '空行丢弃 + 去空白');
});

test('buildContent：必填为空时拒绝保存', () => {
  const def = contentTypeDef('project_outline');
  strictEqual(buildContent(def, { synopsis: '', selling_points: 'x' }).ok, false);
  strictEqual(buildContent(def, { synopsis: 'x', selling_points: '   ' }).ok, false, '全空白行也算空');
  const r = buildContent(def, { synopsis: '', selling_points: '' });
  ok(r.error.includes('必填'), r.error);
});

test('buildContent：JSON 解析失败给出字段名，不抛异常', () => {
  const def = contentTypeDef('episode_script');
  const r = buildContent(def, { script: '{bad json', scenes: '[{"scene_no":1}]' });
  strictEqual(r.ok, false);
  ok(r.error.includes('本集元信息'), r.error);

  const ok2 = buildContent(def, { script: '{"title":"除名之日"}', scenes: '[{"scene_no":1}]' });
  strictEqual(ok2.ok, true);
  strictEqual(ok2.content.script.title, '除名之日');
  strictEqual(ok2.content.scenes.length, 1);
});

test('buildContent：剧本 scenes 为空数组时按必填拒绝（契约 A.4 至少 1 项）', () => {
  const def = contentTypeDef('episode_script');
  strictEqual(buildContent(def, { script: '{}', scenes: '[]' }).ok, false);
});

test('shot_prompts：空串合法（回到 AI 稿）——但契约要求必填键存在', () => {
  const def = contentTypeDef('shot_prompts');
  const r = buildContent(def, { image_prompt: '图', video_prompt: '影' });
  strictEqual(r.ok, true);
  strictEqual(r.content.image_prompt, '图');
  strictEqual(r.content.video_prompt, '影');
});

test('toFormValues：content → 表单值往返一致', () => {
  const def = contentTypeDef('project_outline');
  const content = { title: '除名', synopsis: '简介', selling_points: ['a', 'b'] };
  const v = toFormValues(def, content);
  strictEqual(v.selling_points, 'a\nb');
  const back = buildContent(def, v);
  strictEqual(back.ok, true);
  deepStrictEqual(back.content.selling_points, ['a', 'b']);
});

test('toFormValues：缺字段与 null 都显示为空串，不编造', () => {
  const def = contentTypeDef('shot_prompts');
  deepStrictEqual(toFormValues(def, { image_prompt: null }), { image_prompt: '', video_prompt: '' });
  deepStrictEqual(toFormValues(def, null), { image_prompt: '', video_prompt: '' });
});

// ---------- 冲突 ----------
test('parseConflict：识别 409 冲突体并取当前版本', () => {
  const c = parseConflict({
    detail: '内容已被其他修改更新，请刷新后重试', code: 'CONTENT_VERSION_CONFLICT',
    current_version: 5, current_content_hash: 'sha256:1a2b3c', current_updated_at: '2026-12-15T09:12:00Z',
    etag: '"v5-1a2b3c4d"',
  });
  strictEqual(c.code, 'CONTENT_VERSION_CONFLICT');
  strictEqual(c.currentVersion, 5);
  strictEqual(c.currentHash, 'sha256:1a2b3c');
  strictEqual(c.etag, '"v5-1a2b3c4d"');
});

test('parseConflict：锁定拒绝同样识别；非内容冲突返回 null', () => {
  strictEqual(parseConflict({ code: 'CONTENT_LOCKED', current_version: 4 }).code, 'CONTENT_LOCKED');
  strictEqual(parseConflict({ code: 'SOMETHING_ELSE' }), null);
  strictEqual(parseConflict(null), null);
  strictEqual(parseConflict('string'), null);
  strictEqual(parseConflict({ code: 'CONTENT_VERSION_CONFLICT' }).currentVersion, null, '缺版本号不编造');
});

// ---------- 失效三选一 ----------
test('parseInvalidation：统计受影响集数与产物数，pending 判定', () => {
  const inv = parseInvalidation({
    id: 88, status: 'pending',
    affected_episode_ids: ['ep_1', 'ep_2'], affected_shot_ids: [123, 124],
    options: ['keep_all', 'discard_all', 'discard_selected'],
  });
  strictEqual(inv.id, 88);
  strictEqual(inv.episodeCount, 2);
  strictEqual(inv.shotCount, 2);
  strictEqual(inv.pending, true);
  deepStrictEqual(inv.shotIds, ['123', '124'], '镜 id 统一成字符串');
  strictEqual(parseInvalidation({ id: 1, status: 'kept_all' }).pending, false);
  strictEqual(parseInvalidation(null), null);
  strictEqual(parseInvalidation({}), null, '缺 id 不认');
});

test('buildResolveBody：三选一请求体符合契约', () => {
  deepStrictEqual(buildResolveBody('keep_all', [], '').body, { decision: 'keep_all' });
  deepStrictEqual(buildResolveBody('discard_all', [], '全部重做').body,
    { decision: 'discard_all', note: '全部重做' });
  deepStrictEqual(buildResolveBody('discard_selected', ['ep_1'], '').body,
    { decision: 'discard_selected', episode_ids: ['ep_1'] });
});

test('buildResolveBody：discard_selected 不带集号必须报错', () => {
  const r = buildResolveBody('discard_selected', [], '');
  strictEqual(r.ok, false);
  ok(r.error.includes('至少选择一集'));
});

test('buildResolveBody：备注截断到 512', () => {
  const r = buildResolveBody('keep_all', [], 'x'.repeat(600));
  strictEqual(r.body.note.length, 512);
});

// ---------- 版本 ----------
test('parseVersionList / parseVersionItem：容错解析', () => {
  const { items, total } = parseVersionList({
    total: 2,
    items: [
      { version: 1, content_hash: 'sha256:a', source: 'ai', base_version: null, task_id: 't1', edit_note: '', locked: false, created_at: '2026-12-15 10:00:00' },
      { version: 2, content_hash: 'sha256:b', source: 'human', base_version: 1, edit_note: '人工修正', locked: true, created_at: '2026-12-15 18:00:00' },
      { version: 'x' },   // 脏数据丢弃
    ],
  });
  strictEqual(items.length, 2);
  strictEqual(total, 2);
  strictEqual(items[1].source, 'human');
  strictEqual(items[1].baseVersion, 1);
  strictEqual(items[1].locked, true);
  strictEqual(parseVersionList(null).items.length, 0);
});

test('lastAiWriteAt：取 source=ai 的最新时间；无 AI 版返回空', () => {
  const items = parseVersionList({
    items: [
      { version: 1, source: 'ai', created_at: '2026-12-15 10:00:00' },
      { version: 2, source: 'human', created_at: '2026-12-15 18:00:00' },
      { version: 3, source: 'ai', created_at: '2026-12-15 12:00:00' },
    ],
  }).items;
  strictEqual(lastAiWriteAt(items), '2026-12-15 12:00:00');
  strictEqual(lastAiWriteAt(parseVersionList({ items: [{ version: 1, source: 'human', created_at: 'x' }] }).items), '');
});

// ---------- 真实后端错误体（嵌套 detail）与重试决策 ----------
test('planSaveRetry：409 冲突 → 用返回的 current_version 重试覆盖', () => {
  // 真实后端形状：错误体嵌在 detail 里
  const plan = planSaveRetry({
    detail: {
      detail: '内容已被其他修改更新，请刷新后重试',
      code: 'CONTENT_VERSION_CONFLICT',
      current_version: 5,
      current_content_hash: 'sha256:1a2b3c',
      current_updated_at: '2026-12-15T09:12:00Z',
      etag: '"v5-1a2b3c4d"',
    },
  });
  strictEqual(plan.action, 'conflict');
  strictEqual(plan.version, 5);

  const c = parseConflict({
    detail: { detail: '内容已被其他修改更新', code: 'CONTENT_VERSION_CONFLICT', current_version: 5,
      current_content_hash: 'sha256:1a2b3c', current_updated_at: '2026-12-15T09:12:00Z', etag: '"v5-1a2b3c4d"' },
  });
  strictEqual(c.currentVersion, 5);
  strictEqual(c.currentHash, 'sha256:1a2b3c');
  strictEqual(c.etag, '"v5-1a2b3c4d"');
  strictEqual(c.detail, '内容已被其他修改更新');
});

test('planSaveRetry：422 CONTENT_VERSION_REQUIRED → 自动带当前版本重试一次', () => {
  const plan = planSaveRetry({
    detail: { detail: '保存必须带 expected_version 或 If-Match（不接受无条件覆盖）', code: 'CONTENT_VERSION_REQUIRED' },
  });
  strictEqual(plan.action, 'need_version');
});

test('planSaveRetry：409 CONTENT_LOCKED → 提示需人工解锁，不重试', () => {
  const plan = planSaveRetry({
    detail: { detail: '该内容已被人工锁定，自动重跑会覆盖人工稿', code: 'CONTENT_LOCKED', current_version: 4, locked_by: 'human' },
  });
  strictEqual(plan.action, 'locked');
  const c = parseConflict({ detail: { code: 'CONTENT_LOCKED', current_version: 4 } });
  strictEqual(c.code, 'CONTENT_LOCKED');
  strictEqual(c.currentVersion, 4);
});

test('planSaveRetry：平铺（契约文档形状）与嵌套（真实后端）都认', () => {
  strictEqual(planSaveRetry({ code: 'CONTENT_VERSION_CONFLICT', current_version: 7 }).version, 7);
  strictEqual(planSaveRetry({ detail: { code: 'CONTENT_VERSION_CONFLICT', current_version: 7 } }).version, 7);
  strictEqual(planSaveRetry({ detail: { code: 'CONTENT_VERSION_REQUIRED' } }).action, 'need_version');
});

test('planSaveRetry：其它错误原样给文案，不误判成冲突', () => {
  const plan = planSaveRetry({ detail: { detail: '内容版本表未就绪', code: 'CONTENT_SCHEMA_MISSING' } });
  strictEqual(plan.action, 'none');
  strictEqual(plan.message, '内容版本表未就绪');
  strictEqual(planSaveRetry(null).action, 'none');
});

test('staleBadge：只有明确布尔才是确定态，缺失一律未知', () => {
  deepStrictEqual(staleBadge(true), { label: '待重生成', determinate: true });
  deepStrictEqual(staleBadge(false), { label: '无需重生成', determinate: true });
  for (const v of [undefined, null, 'true', 1, {}]) {
    deepStrictEqual(staleBadge(v), { label: '未知', determinate: false }, String(v));
  }
});
