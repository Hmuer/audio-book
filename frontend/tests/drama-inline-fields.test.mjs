/**
 * W230 字段化编辑 / 合并保存 / 原位块交互 纯逻辑回归。
 * 纯 node：`node --test tests/drama-inline-fields.test.mjs`
 * 逻辑与 frontend/src/lib/drama.ts 同源（内联镜像）。
 */
import { deepStrictEqual, ok, strictEqual } from 'node:assert';
import { test } from 'node:test';

// ---------- 镜像 ----------
function getPath(obj, path) {
  let cur = obj;
  for (const k of path) { if (cur == null || typeof cur !== 'object') return undefined; cur = cur[k]; }
  return cur;
}
function setPath(obj, path, value) {
  if (!path.length) return obj;
  let cur = obj;
  for (let i = 0; i < path.length - 1; i++) {
    const k = path[i];
    if (cur[k] == null || typeof cur[k] !== 'object') cur[k] = {};
    cur = cur[k];
  }
  cur[path[path.length - 1]] = value;
  return obj;
}
function deepClone(v) { try { return JSON.parse(JSON.stringify(v ?? null)); } catch { return v; } }
function findJsonErrorPos(raw) {
  const n = raw.length;
  let i = 0, inStr = false, esc = false, prev = '';
  while (i < n) {
    const ch = raw[i];
    if (inStr) {
      if (esc) esc = false;
      else if (ch === '\\') esc = true;
      else if (ch === '"') inStr = false;
      i++; continue;
    }
    if (ch === '"') { inStr = true; prev = '"'; i++; continue; }
    if (ch === ' ' || ch === '\n' || ch === '\t' || ch === '\r') { i++; continue; }
    if (ch === '}' || ch === ']') {
      if (prev === ',' || prev === ':' || prev === '{' || prev === '[' || prev === '') return i;
      prev = ch; i++; continue;
    }
    if (ch === ',') {
      if (prev === ',' || prev === ':' || prev === '{' || prev === '[' || prev === '') return i;
      prev = ch; i++; continue;
    }
    if (ch === '{' || ch === '[' || ch === ':') { prev = ch; i++; continue; }
    if (/[0-9a-zA-Z.+\-]/.test(ch)) {
      while (i < n && /[0-9a-zA-Z.+\-]/.test(raw[i])) i++;
      prev = 'v'; continue;
    }
    return i;
  }
  if (inStr) return n;
  if (prev === ',' || prev === ':') return n;
  return -1;
}
function jsonParseError(raw) {
  try { JSON.parse(raw); return null; } catch (e) {
    const msg = String(e?.message || 'JSON 解析失败');
    let pos = -1;
    const m = msg.match(/position\s+(\d+)/i);
    if (m) pos = Number(m[1]);
    if (pos < 0) pos = findJsonErrorPos(raw);
    if (pos >= 0) {
      const before = raw.slice(0, pos);
      const line = before.split('\n').length;
      const col = pos - before.lastIndexOf('\n');
      return `第 ${line} 行第 ${col} 列：${msg}`;
    }
    return msg;
  }
}
const fp = (f) => (f.path && f.path.length ? f.path : [f.key]);

function toFormValues(def, content) {
  const c = content || {};
  const out = {};
  for (const f of def.fields) {
    if (f.kind === 'objectList') continue;
    const v = getPath(c, fp(f));
    if (v == null) out[f.key] = '';
    else if (f.kind === 'lines') out[f.key] = Array.isArray(v) ? v.join('\n') : String(v);
    else if (f.kind === 'json') out[f.key] = typeof v === 'string' ? v : JSON.stringify(v, null, 2);
    else out[f.key] = String(v);
  }
  return out;
}
function listRows(def, content) {
  const c = content || {};
  const out = {};
  for (const f of def.fields) {
    if (f.kind !== 'objectList') continue;
    const v = getPath(c, fp(f));
    out[f.key] = Array.isArray(v) ? v.map(x => (x && typeof x === 'object' ? { ...x } : {})) : [];
  }
  return out;
}
function uncoveredEntries(def, content) {
  const c = content || {};
  const covered = new Set();
  for (const f of def.fields) { const p = fp(f); covered.add(p.join('.')); if (p.length > 1) covered.add(p[0]); }
  const out = [];
  const walk = (obj, prefix, depth) => {
    if (!obj || typeof obj !== 'object' || Array.isArray(obj)) return;
    for (const k of Object.keys(obj)) {
      const p = [...prefix, k];
      const key = p.join('.');
      const v = obj[k];
      const isObj = v && typeof v === 'object' && !Array.isArray(v);
      if (covered.has(key)) {
        if (isObj && depth < 3) walk(v, p, depth + 1);
        continue;
      }
      if (k.startsWith('_')) { out.push({ path: key, value: v }); continue; }
      if (isObj && depth < 3) { walk(v, p, depth + 1); continue; }
      out.push({ path: key, value: v });
    }
  };
  walk(c, [], 0);
  return out;
}
function mergeContent(def, values, base, lists) {
  const content = deepClone(base || {});
  for (const f of def.fields) {
    const path = fp(f);
    if (f.kind === 'objectList') {
      const rows = (lists && lists[f.key]) || [];
      if (f.required && rows.length === 0) return { ok: false, error: `「${f.label}」至少需要 1 项` };
      const merged = rows.map((row, idx) => {
        const next = { ...(row || {}) };
        for (const it of f.itemFields || []) {
          const raw = String(next[it.key] ?? '').trim();
          if (it.kind === 'lines') next[it.key] = raw ? raw.split('\n').map(x => x.trim()).filter(Boolean) : [];
          else if (it.kind === 'json') {
            if (!raw) { next[it.key] = {}; continue; }
            const err = jsonParseError(raw);
            if (err) return { __error: `「${f.label}」第 ${idx + 1} 项的「${it.label}」${err}` };
            next[it.key] = JSON.parse(raw);
          } else next[it.key] = raw;
        }
        return next;
      });
      const bad = merged.find(r => r && r.__error);
      if (bad) return { ok: false, error: String(bad.__error) };
      setPath(content, path, merged);
      continue;
    }
    const raw = (values[f.key] ?? '').trim();
    if (f.kind === 'lines') setPath(content, path, raw ? raw.split('\n').map(x => x.trim()).filter(Boolean) : []);
    else if (f.kind === 'json') {
      if (!raw) { if (f.required) return { ok: false, error: `「${f.label}」必填` }; setPath(content, path, path[path.length - 1] === 'scenes' ? [] : {}); continue; }
      const err = jsonParseError(raw);
      if (err) return { ok: false, error: `「${f.label}」${err}` };
      setPath(content, path, JSON.parse(raw));
    } else setPath(content, path, raw);
    if (f.required) {
      const v = getPath(content, path);
      if (v == null || v === '' || (Array.isArray(v) && v.length === 0)) return { ok: false, error: `「${f.label}」必填` };
    }
  }
  for (const k of def.requiredKeys) {
    if (content[k] === undefined) {
      content[k] = (k === 'scenes' || k === 'selling_points') ? []
        : (['profile', 'desc', 'overrides', 'script', 'outline'].includes(k) ? {} : '');
    }
  }
  return { ok: true, content };
}

// 字段定义（与 drama.ts 一致的那几类）
const ASSET_PROFILE = {
  type: 'asset_profile', label: '设定', requiredKeys: ['name', 'profile', 'desc'],
  fields: [
    { key: 'name', label: '名称', kind: 'text', required: true },
    { key: 'role_type', label: '类型', kind: 'text', required: false },
    { key: 'profile.speech_style', label: '语言风格', kind: 'text', required: false, path: ['profile', 'speech_style'] },
    { key: 'profile.tags', label: '标签', kind: 'lines', required: false, path: ['profile', 'tags'] },
    { key: 'desc.locked_prompt', label: '外观锚描述', kind: 'longtext', required: false, path: ['desc', 'locked_prompt'] },
    { key: 'voice.voice_id', label: '音色 ID', kind: 'text', required: false, path: ['voice', 'voice_id'] },
    { key: 'voice.speed', label: '语速', kind: 'text', required: false, path: ['voice', 'speed'] },
  ],
};
const ASSET_STATE = {
  type: 'asset_state', label: '角色卡描述', requiredKeys: ['label', 'locked_prompt', 'overrides'],
  fields: [
    { key: 'label', label: '状态名', kind: 'text', required: true },
    { key: 'locked_prompt', label: '外观锚描述', kind: 'longtext', required: true },
  ],
};
const EPISODE_SCRIPT = {
  type: 'episode_script', label: '剧本', requiredKeys: ['script', 'scenes'],
  fields: [
    { key: 'script.title', label: '本集标题', kind: 'text', required: false, path: ['script', 'title'] },
    { key: 'script.beats', label: '节拍', kind: 'lines', required: false, path: ['script', 'beats'] },
    {
      key: 'scenes', label: '分场正文', kind: 'objectList', required: true,
      itemFields: [
        { key: 'scene_no', label: '场号', kind: 'text', required: false },
        { key: 'characters', label: '出场人物', kind: 'lines', required: false },
        { key: 'content', label: '正文', kind: 'longtext', required: false },
      ],
    },
  ],
};

// ---------- 1. 字段化渲染 ----------
test('字段化渲染：按路径取值，JSON 键不再甩给用户', () => {
  const v = toFormValues(ASSET_PROFILE, {
    name: '沈砚', role_type: 'character',
    profile: { speech_style: '冷峻', tags: ['腹黑', '成长'] },
    desc: { locked_prompt: '青色襕衫' },
    voice: { voice_id: 'v_1', speed: 1.1 },
  });
  strictEqual(v.name, '沈砚');
  strictEqual(v['profile.speech_style'], '冷峻');
  strictEqual(v['profile.tags'], '腹黑\n成长');
  strictEqual(v['desc.locked_prompt'], '青色襕衫');
  strictEqual(v['voice.voice_id'], 'v_1');
  strictEqual(v['voice.speed'], '1.1');
  // 没有任何 json 类型的可编辑字段
  ok(ASSET_PROFILE.fields.every(f => f.kind !== 'json'), '资产设定不应再有裸 JSON 字段');
  // 列表字段单独取行
  const rows = listRows(EPISODE_SCRIPT, { scenes: [{ scene_no: '1-1', content: '雨夜' }] });
  strictEqual(rows.scenes.length, 1);
  strictEqual(rows.scenes[0].scene_no, '1-1');
});

// ---------- 2. 未知键折叠 ----------
test('未知键折叠：未字段化的键进「高级」区，不丢弃', () => {
  const extra = uncoveredEntries(ASSET_PROFILE, {
    name: '沈砚',
    profile: { speech_style: '冷峻', _sources: { speech_style: 'user' }, _locked_by_user: ['speech_style'] },
    desc: { locked_prompt: 'x', extra_nested: { a: 1 } },
    voice: { voice_id: 'v_1', unknown_voice_key: 'keep' },
    kind: 'character',
  });
  const paths = extra.map(e => e.path).sort();
  ok(paths.includes('kind'), paths.join(','));
  ok(paths.includes('profile._sources'), paths.join(','));
  ok(paths.includes('profile._locked_by_user'), paths.join(','));
  ok(paths.includes('desc.extra_nested.a'), `深层键应保留：${paths.join(',')}`);
  ok(paths.includes('voice.unknown_voice_key'), paths.join(','));
  // 已字段化的键不进高级区
  ok(!paths.includes('name') && !paths.includes('profile.speech_style') && !paths.includes('desc.locked_prompt'));
});

// ---------- 3. 合并保存不丢键 ----------
test('合并保存：只改字段化的键，未知键与必需键原样保留', () => {
  const base = {
    name: '沈砚', kind: 'character', role_type: 'character',
    profile: { speech_style: '冷峻', _locked_by_user: ['speech_style'], deep: { x: 1 } },
    desc: { locked_prompt: '旧锚', keep_me: true },
    voice: { voice_id: 'v_1', speed: 1.0, unknown_voice_key: 'keep' },
  };
  const values = toFormValues(ASSET_PROFILE, base);
  values['desc.locked_prompt'] = '新外观锚';
  values['voice.voice_id'] = 'v_2';
  const r = mergeContent(ASSET_PROFILE, values, base);
  strictEqual(r.ok, true);
  strictEqual(r.content.desc.locked_prompt, '新外观锚');
  strictEqual(r.content.voice.voice_id, 'v_2');
  // 未字段化的键必须还在
  strictEqual(r.content.kind, 'character');
  deepStrictEqual(r.content.profile._locked_by_user, ['speech_style']);
  deepStrictEqual(r.content.profile.deep, { x: 1 });
  strictEqual(r.content.desc.keep_me, true);
  strictEqual(r.content.voice.unknown_voice_key, 'keep');
  // 必需键存在（服务端不会 422）
  ok('profile' in r.content && 'desc' in r.content && 'name' in r.content);
  // 不修改原对象
  strictEqual(base.desc.locked_prompt, '旧锚');
});

test('合并保存：列表字段逐项合并，项内未知键保留', () => {
  const base = { script: { title: '除名之日' }, scenes: [{ scene_no: '1-1', content: '旧正文', custom: 1 }] };
  const values = toFormValues(EPISODE_SCRIPT, base);
  const lists = listRows(EPISODE_SCRIPT, base);
  lists.scenes[0].content = '新正文';
  const r = mergeContent(EPISODE_SCRIPT, values, base, lists);
  strictEqual(r.ok, true);
  strictEqual(r.content.scenes[0].content, '新正文');
  strictEqual(r.content.scenes[0].custom, 1, '项内未知键保留');
  strictEqual(r.content.script.title, '除名之日');
});

test('合并保存：必需键缺失时补空值，不静默丢字段', () => {
  const r = mergeContent(ASSET_STATE, { label: '常态', locked_prompt: '青色襕衫' }, {});
  strictEqual(r.ok, true);
  deepStrictEqual(r.content.overrides, {}, '契约必需键 overrides 要存在');
});

// ---------- 4. JSON 损坏阻止保存 ----------
test('JSON 损坏：阻止保存并给出行号/字段名', () => {
  const def = {
    type: 'x', label: 'x', requiredKeys: [],
    fields: [{ key: 'blob', label: '原始数据', kind: 'json', required: false }],
  };
  const r = mergeContent(def, { blob: '{\n  "a": 1,\n  "b": \n}' }, {});
  strictEqual(r.ok, false, '解析失败必须阻止保存');
  ok(r.error.includes('原始数据'), r.error);
  ok(/第 \d+ 行第 \d+ 列/.test(r.error), `要有行列号：${r.error}`);

  // 合法 JSON 正常通过
  const ok2 = mergeContent(def, { blob: '{"a":1}' }, {});
  strictEqual(ok2.ok, true);
  deepStrictEqual(ok2.content.blob, { a: 1 });
});

test('JSON 损坏：列表项里的 JSON 报错带项号与字段名', () => {
  const def = {
    type: 'x', label: '分场', requiredKeys: [],
    fields: [{
      key: 'rows', label: '分场', kind: 'objectList', required: false,
      itemFields: [{ key: 'meta', label: '附加', kind: 'json', required: false }],
    }],
  };
  const r = mergeContent(def, {}, {}, { rows: [{ meta: '{bad' }] });
  strictEqual(r.ok, false);
  ok(r.error.includes('第 1 项') && r.error.includes('附加'), r.error);
});

// ---------- 5. 保存按钮在头部（纯逻辑：脏检查与状态） ----------
test('保存按钮：仅在有改动时可点，撤销后回到已保存态', () => {
  const def = ASSET_PROFILE;
  const base = { name: '沈砚', profile: { speech_style: '冷峻' }, desc: { locked_prompt: '锚' }, voice: {} };
  const original = toFormValues(def, base);
  const changed = (vals) => def.fields
    .filter(f => (vals[f.key] ?? '') !== (original[f.key] ?? '')).map(f => f.key);

  strictEqual(changed({ ...original }).length, 0, '无改动 → 不显示保存');
  strictEqual(changed({ ...original, name: '沈砚2' }).length, 1);
  strictEqual(changed({ ...original }).length, 0, '撤销后回到无改动');
});

// ---------- 6. 无图/有图两种按钮文案 ----------
test('出图按钮文案：无图「生成定妆图」，有图「重新生成」', () => {
  const labelOf = (a) => (a.status === 'imaged' && !!a.image_path ? '重新生成' : '生成定妆图');
  strictEqual(labelOf({ status: 'draft', image_path: null }), '生成定妆图');
  strictEqual(labelOf({ status: 'imaged', image_path: '/x.png' }), '重新生成');
  strictEqual(labelOf({ status: 'failed', image_path: null }), '生成定妆图');
  strictEqual(labelOf({ status: 'imaged', image_path: null }), '生成定妆图', '状态说已出图但没文件 → 仍按无图');
});
