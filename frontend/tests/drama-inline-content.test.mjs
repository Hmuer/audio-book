/**
 * 内容原位编辑（W226）纯逻辑回归。
 * 纯 node：`node --test tests/drama-inline-content.test.mjs`
 * 逻辑与 frontend/src/lib/drama.ts 同源（内联镜像）。
 * 覆盖：字段渲染、脏检查、保存成功状态推进、409 冲突分支、失效分支、折叠展开。
 */
import { deepStrictEqual, ok, strictEqual } from 'node:assert';
import { test } from 'node:test';

// ---------- 镜像 ----------
const CONTENT_TYPES = [
  { type: 'shot_prompts', label: '分镜提示词', requiredKeys: ['image_prompt', 'video_prompt'],
    fields: [
      { key: 'image_prompt', label: '分镜图提示词', kind: 'longtext', required: true },
      { key: 'video_prompt', label: '分镜视频提示词', kind: 'longtext', required: true },
    ] },
  { type: 'episode_script', label: '剧本', requiredKeys: ['script', 'scenes'],
    fields: [
      { key: 'script', label: '本集元信息', kind: 'json', required: true },
      { key: 'scenes', label: '分场正文', kind: 'json', required: true },
    ] },
  { type: 'project_outline', label: '全局大纲', requiredKeys: ['synopsis', 'selling_points'],
    fields: [
      { key: 'title', label: '标题', kind: 'text', required: false },
      { key: 'synopsis', label: '故事简介', kind: 'longtext', required: true },
      { key: 'selling_points', label: '核心看点', kind: 'lines', required: true },
    ] },
];
function contentTypeDef(t) { return CONTENT_TYPES.find(x => x.type === t) || null; }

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

function buildContent(def, values) {
  const content = {};
  for (const f of def.fields) {
    const raw = (values[f.key] ?? '').trim();
    if (f.kind === 'lines') content[f.key] = raw ? raw.split('\n').map(x => x.trim()).filter(Boolean) : [];
    else if (f.kind === 'json') {
      if (!raw) { if (f.required) return { ok: false, error: `「${f.label}」必填` }; content[f.key] = f.key === 'scenes' ? [] : {}; continue; }
      try { content[f.key] = JSON.parse(raw); } catch { return { ok: false, error: `「${f.label}」JSON 解析失败` }; }
    } else content[f.key] = raw;
    if (f.required) {
      const v = content[f.key];
      if (v == null || v === '' || (Array.isArray(v) && v.length === 0)) return { ok: false, error: `「${f.label}」必填` };
    }
  }
  return { ok: true, content };
}

function countChars(text) { return typeof text === 'string' ? text.trim().length : 0; }
function estimateRows(text, min = 3, max = 24, charsPerLine = 42) {
  const t = typeof text === 'string' ? text : '';
  if (!t) return min;
  const lines = t.split('\n').reduce((n, line) => n + Math.max(1, Math.ceil(line.length / charsPerLine)), 0);
  return Math.max(min, Math.min(max, lines));
}
function isLongContent(text, lines = 12, charsPerLine = 42) {
  const t = typeof text === 'string' ? text : '';
  if (!t) return false;
  return t.split('\n').reduce((n, line) => n + Math.max(1, Math.ceil(line.length / charsPerLine)), 0) > lines;
}
function collapseLabel(text) { return `展开全文（共 ${countChars(text)} 字）`; }

function changedFields(def, values, original) {
  return def.fields.filter(f => (values[f.key] ?? '') !== (original[f.key] ?? '')).map(f => f.key);
}

function nextInlineState(prev, resp) {
  const n = Number(resp?.version);
  return {
    version: Number.isFinite(n) ? n : prev.version,
    etag: String(resp?.etag || prev.etag || ''),
    source: String(resp?.source || 'human'),
    locked: resp?.locked != null ? !!resp.locked : prev.locked,
    updatedAt: String(resp?.created_at || resp?.updated_at || prev.updatedAt || ''),
  };
}

function normalizeContentError(body) {
  if (!body || typeof body !== 'object') return { code: '', message: '', payload: {} };
  const nested = (body.detail && typeof body.detail === 'object') ? body.detail : null;
  const payload = nested || body;
  return {
    code: String(payload.code || body.code || ''),
    message: String((typeof body.detail === 'string' ? body.detail : '') || payload.detail || payload.message || ''),
    payload,
  };
}
function parseConflict(body) {
  const { code, message, payload } = normalizeContentError(body);
  if (code !== 'CONTENT_VERSION_CONFLICT' && code !== 'CONTENT_LOCKED') return null;
  const n = Number(payload.current_version);
  return {
    detail: message || '内容已被其他修改更新，请刷新后重试', code,
    currentVersion: Number.isFinite(n) ? n : null,
    currentHash: String(payload.current_content_hash || ''),
    currentUpdatedAt: String(payload.current_updated_at || ''),
    etag: String(payload.etag || ''),
  };
}
function conflictBar(c) {
  if (!c) return { text: '', canOverwrite: false };
  if (c.code === 'CONTENT_LOCKED') return { text: 'AI 已锁定该内容，需人工解锁后才能保存', canOverwrite: false };
  const v = c.currentVersion;
  return { text: v != null ? `服务器上的内容已被改过（现有 v${v}）` : '服务器上的内容已被改过', canOverwrite: v != null };
}

const INVALIDATION_DECISIONS = [
  { key: 'keep_all', label: '全部保留', desc: '保留现有下游产物，只清 stale 标记；不提交任何任务' },
  { key: 'discard_all', label: '全部作废', desc: '受影响集/镜全部标 stale，由你手动触发生成' },
  { key: 'discard_selected', label: '只作废所选集', desc: '仅所选集标 stale，其余按保留处理' },
];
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
function invalidationPanel(inv) {
  if (!inv || !inv.pending) return { visible: false, title: '', episodeIds: [], shotCount: 0, options: [] };
  return {
    visible: true,
    title: `内容已更新，下游怎么处理？（受影响 ${inv.episodeCount} 集 · ${inv.shotCount} 个分镜产物）`,
    episodeIds: inv.episodeIds, shotCount: inv.shotCount, options: INVALIDATION_DECISIONS,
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

// ---------- 1. 字段渲染 ----------
test('字段渲染：按 contentTypeDef 顺序产出「小标题 + textarea」的值', () => {
  const def = contentTypeDef('project_outline');
  const values = toFormValues(def, { title: '除名', synopsis: '沈砚被除名。', selling_points: ['反套路', '打脸快'] });
  deepStrictEqual(Object.keys(values), ['title', 'synopsis', 'selling_points'], '顺序与字段定义一致');
  strictEqual(values.selling_points, '反套路\n打脸快');
  // 行数估算：空值取最小行，长文按行数
  strictEqual(estimateRows('', 3), 3);
  ok(estimateRows('a\nb\nc\nd', 3) >= 4);
  strictEqual(estimateRows('x'.repeat(2000), 3, 24), 24, '封顶最大行数');
  // 必填校验仍生效（原位编辑不绕过契约）
  strictEqual(buildContent(def, { title: 'x', synopsis: '', selling_points: 'a' }).ok, false);
});

// ---------- 2. 脏检查 ----------
test('脏检查：changedFields 只报真正改动的字段', () => {
  const def = contentTypeDef('shot_prompts');
  const original = { image_prompt: '图', video_prompt: '影' };
  deepStrictEqual(changedFields(def, { ...original }, original), [], '无改动');
  deepStrictEqual(changedFields(def, { image_prompt: '图2', video_prompt: '影' }, original), ['image_prompt']);
  deepStrictEqual(changedFields(def, { image_prompt: '图2', video_prompt: '影2' }, original),
    ['image_prompt', 'video_prompt']);
  // 撤销后回到无改动
  const reverted = { ...original };
  deepStrictEqual(changedFields(def, reverted, original), []);
});

// ---------- 3. 保存成功 ----------
test('保存成功：版本号 +1、etag/source/时间原地更新', () => {
  const prev = { version: 3, etag: '"v3-aaa"', source: 'ai', locked: false, updatedAt: '2026-12-15 10:00:00' };
  const next = nextInlineState(prev, {
    version: 4, etag: '"v4-bbb"', source: 'human', locked: true, created_at: '2026-12-16 01:00:00',
  });
  strictEqual(next.version, 4);
  strictEqual(next.etag, '"v4-bbb"');
  strictEqual(next.source, 'human');
  strictEqual(next.locked, true);
  strictEqual(next.updatedAt, '2026-12-16 01:00:00');
  // 响应缺字段时保留旧值，不编造
  const keep = nextInlineState(prev, { version: 4 });
  strictEqual(keep.etag, '"v3-aaa"');
  strictEqual(keep.updatedAt, '2026-12-15 10:00:00');
});

// ---------- 4. 409 冲突分支 ----------
test('409 冲突：块内提示条文案 + 可覆盖性（用返回的 current_version 重试）', () => {
  const c = parseConflict({
    detail: { detail: '内容已被其他修改更新，请刷新后重试', code: 'CONTENT_VERSION_CONFLICT',
      current_version: 5, current_content_hash: 'sha256:1a2b', etag: '"v5-1a2b3c4d"' },
  });
  const bar = conflictBar(c);
  strictEqual(bar.text, '服务器上的内容已被改过（现有 v5）');
  strictEqual(bar.canOverwrite, true);
  strictEqual(c.currentVersion, 5, '覆盖重试用这个版本号');

  const locked = conflictBar(parseConflict({ detail: { code: 'CONTENT_LOCKED', current_version: 4 } }));
  strictEqual(locked.canOverwrite, false, '锁定不给覆盖按钮');
  ok(locked.text.includes('锁定'));
  strictEqual(conflictBar(null).text, '');
});

// ---------- 5. 失效分支 ----------
test('失效分支：pending 才展开面板，显示受影响集数与产物数', () => {
  const inv = parseInvalidation({
    id: 88, status: 'pending', affected_episode_ids: ['ep_1', 'ep_2'], affected_shot_ids: [101, 102],
    options: ['keep_all', 'discard_all', 'discard_selected'],
  });
  const panel = invalidationPanel(inv);
  strictEqual(panel.visible, true);
  ok(panel.title.includes('受影响 2 集'), panel.title);
  ok(panel.title.includes('2 个分镜产物'));
  deepStrictEqual(panel.episodeIds, ['ep_1', 'ep_2']);
  strictEqual(panel.options.length, 3);

  strictEqual(invalidationPanel(parseInvalidation({ id: 1, status: 'kept_all' })).visible, false, '已处理不展开');
  strictEqual(invalidationPanel(null).visible, false);

  deepStrictEqual(buildResolveBody('discard_selected', ['ep_1'], '').body,
    { decision: 'discard_selected', episode_ids: ['ep_1'] });
  strictEqual(buildResolveBody('discard_selected', [], '').ok, false, '不选集不允许提交');
});

// ---------- 6. 折叠展开 ----------
test('折叠展开：超 12 行才算长文，展开文案带字数', () => {
  const short = '第一场\n第二场\n第三场';
  strictEqual(isLongContent(short, 12), false);
  const long = Array.from({ length: 20 }, (_, i) => `第 ${i + 1} 场：雨夜长街，灯笼摇晃`).join('\n');
  strictEqual(isLongContent(long, 12), true);
  strictEqual(collapseLabel(long), `展开全文（共 ${countChars(long)} 字）`);
  ok(collapseLabel(long).includes('字'));
  strictEqual(isLongContent('', 12), false);
  // 折叠阈值可配
  strictEqual(isLongContent('a\nb\nc', 2), true);
});
