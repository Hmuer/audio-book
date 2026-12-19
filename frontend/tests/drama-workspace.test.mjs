/**
 * 漫剧工作台重构（阶段 1）纯逻辑回归：卷集路由、双工作区常量、集状态过滤、prompt 三段解析。
 * 纯 node：`node --test tests/drama-workspace.test.mjs`
 *
 * 逻辑与 frontend/src/lib/drama.ts 同源（plain node 不能 import TS，内联镜像，
 * 与 tests/drama-status.test.mjs 同一做法）。
 */
import { deepStrictEqual, ok, strictEqual } from 'node:assert';
import { test } from 'node:test';

// --- mirror: parseDramaRoute（阶段 1 扩展） ---
function parseDramaRoute(hash) {
  const h = hash.replace(/^#/, '').replace(/\/+$/, '');
  if (h === '/drama' || h === '') return { name: 'drama-list' };
  const mBase = h.match(/^\/drama\/([^/]+)$/);
  if (mBase) return { name: 'drama-workbench', id: decodeURIComponent(mBase[1]) };
  const mGlobal = h.match(/^\/drama\/([^/]+)\/global\/([^/]+)$/);
  if (mGlobal) return { name: 'drama-workbench', id: decodeURIComponent(mGlobal[1]), globalTab: decodeURIComponent(mGlobal[2]) };
  // W344：短式 #/drama/:id/ep/:idx（不带卷号）
  const mEpShort = h.match(/^\/drama\/([^/]+)\/ep\/(\d+)(?:\/([^/]+))?$/);
  if (mEpShort) {
    const ep = Number(mEpShort[2]);
    if (!Number.isFinite(ep) || ep < 1) return null;
    return {
      name: 'drama-workbench',
      id: decodeURIComponent(mEpShort[1]),
      ep,
      ...(mEpShort[3] ? { stage: decodeURIComponent(mEpShort[3]) } : {}),
    };
  }
  const mEp = h.match(/^\/drama\/([^/]+)\/vol\/(\d+)\/ep\/(\d+)(?:\/([^/]+))?$/);
  if (mEp) {
    const vol = Number(mEp[2]);
    const ep = Number(mEp[3]);
    if (!Number.isFinite(vol) || vol < 1 || !Number.isFinite(ep) || ep < 1) return null;
    return {
      name: 'drama-workbench',
      id: decodeURIComponent(mEp[1]),
      vol, ep,
      ...(mEp[4] ? { stage: decodeURIComponent(mEp[4]) } : {}),
    };
  }
  return null;
}

function buildWorkbenchHash(id, pos) {
  const base = `#/drama/${encodeURIComponent(id)}`;
  if (!pos) return base;
  if (pos.globalTab) return `${base}/global/${encodeURIComponent(pos.globalTab)}`;
  // W344：集内定位统一用短式 /ep/:idx
  if (pos.ep) {
    return `${base}/ep/${pos.ep}${pos.stage ? `/${encodeURIComponent(pos.stage)}` : ''}`;
  }
  return base;
}

// --- mirror: 集状态过滤 ---
const TEXT_READY = ['scripted', 'confirmed'];
function isTextReady(ep) { return TEXT_READY.includes(String(ep?.text_status || '')); }
function isFilmed(ep) {
  const m = String(ep?.media_status || '');
  if (m) return ['voiced', 'video_ready', 'composed', 'exported'].includes(m);
  return ['voiced', 'video_ready', 'composed', 'exported'].includes(String(ep?.status || ''));
}
function matchEpisodeFilter(ep, filter) {
  if (filter === 'all') return true;
  const text = isTextReady(ep);
  const filmed = isFilmed(ep);
  if (filter === 'no_text') return !text;
  if (filter === 'text_only') return text && !filmed;
  return filmed;
}
function episodeProgressMeta(ep) {
  if (String(ep?.status || '') === 'failed') return { label: '已失败', tone: 'bad' };
  if (isFilmed(ep)) return { label: '已成片', tone: 'ok' };
  if (isTextReady(ep)) return { label: '已出本', tone: 'cold' };
  return { label: '待出本', tone: 'muted' };
}

// --- mirror: prompt 三段解析 ---
function pickText(v) { return (typeof v === 'string' && v.trim()) ? v : null; }
function asObj(v) {
  return (v && typeof v === 'object' && !Array.isArray(v)) ? v : {};
}
function resolvePromptView(shot) {
  const s = shot || {};
  const pj = asObj(s.prompt_json);
  const pl = asObj(s.prompt);
  const styleLock = pickText(pj.style_lock) ?? pickText(pl.style_lock) ?? pickText(s.style_lock);
  const contentZh = pickText(pj.content_cn) ?? pickText(pj.content)
    ?? pickText(pl.content_cn) ?? pickText(pl.content)
    ?? pickText(s.content_cn) ?? pickText(s.content)
    ?? pickText(s.image_prompt);
  const contentEn = pickText(pj.content_en) ?? pickText(pl.content_en) ?? pickText(s.content_en);
  const negative = pickText(pj.negative) ?? pickText(pl.negative) ?? pickText(s.negative);
  const sections = [
    { key: 'style_lock', label: '英文风格锁', text: styleLock, chars: styleLock?.length ?? 0, lang: 'en' },
    { key: 'content', label: '中文内容', text: contentZh, chars: contentZh?.length ?? 0, lang: 'zh' },
    { key: 'negative', label: '负向词', text: negative, chars: negative?.length ?? 0, lang: 'en' },
  ];
  return {
    sections, order: ['style_lock', 'content', 'negative'],
    hasAny: sections.some(x => x.text),
    enGeneratedFromZh: !!(styleLock || contentEn || negative),
  };
}
function resolveContentEn(shot) {
  const s = shot || {};
  const pj = asObj(s.prompt_json);
  const pl = asObj(s.prompt);
  return pickText(pj.content_en) ?? pickText(pl.content_en) ?? pickText(s.content_en);
}

// ============ 1. 卷集路由 ============
test('路由：#/drama/:id/vol/3/ep/120/shots 解析出卷、集、阶段', () => {
  deepStrictEqual(parseDramaRoute('#/drama/dp1/vol/3/ep/120/shots'), {
    name: 'drama-workbench', id: 'dp1', vol: 3, ep: 120, stage: 'shots',
  });
});

test('路由：卷集不带阶段', () => {
  deepStrictEqual(parseDramaRoute('#/drama/dp1/vol/1/ep/1'), {
    name: 'drama-workbench', id: 'dp1', vol: 1, ep: 1,
  });
});

test('路由：全局工作区 Tab', () => {
  deepStrictEqual(parseDramaRoute('#/drama/dp1/global/volumes'), {
    name: 'drama-workbench', id: 'dp1', globalTab: 'volumes',
  });
});

test('路由：向后兼容 #/drama/:id 与 #/drama', () => {
  deepStrictEqual(parseDramaRoute('#/drama/dp1'), { name: 'drama-workbench', id: 'dp1' });
  deepStrictEqual(parseDramaRoute('#/drama'), { name: 'drama-list' });
});

test('路由：卷号/集号为 0 或非法 → 不匹配（避免误定位）', () => {
  strictEqual(parseDramaRoute('#/drama/dp1/vol/0/ep/1'), null);
  strictEqual(parseDramaRoute('#/drama/dp1/vol/1/ep/0'), null);
  strictEqual(parseDramaRoute('#/drama/dp1/vol/abc/ep/1'), null);
});

test('路由：非漫剧 hash 不匹配', () => {
  strictEqual(parseDramaRoute('#/inspiration/1'), null);
  strictEqual(parseDramaRoute('#/novel/job_1'), null);
});

test('buildWorkbenchHash：卷集 / 阶段 / 全局 Tab / 兜底', () => {
  strictEqual(buildWorkbenchHash('dp1', { vol: 3, ep: 120, stage: 'shots' }), '#/drama/dp1/ep/120/shots');
  strictEqual(buildWorkbenchHash('dp1', { vol: 2, ep: 5 }), '#/drama/dp1/ep/5');
  strictEqual(buildWorkbenchHash('dp1', { globalTab: 'outline' }), '#/drama/dp1/global/outline');
  strictEqual(buildWorkbenchHash('dp1'), '#/drama/dp1');
  // 缺卷或缺集时不生成半截地址
  strictEqual(buildWorkbenchHash('dp1', { vol: 2 }), '#/drama/dp1');
});

test('路由往返：build → parse 一致', () => {
  const h = buildWorkbenchHash('dp x', { vol: 7, ep: 140, stage: 'tts' });
  strictEqual(h, '#/drama/dp%20x/ep/140/tts');
  const r = parseDramaRoute(h);
  // W344：短式不带卷号；卷由集号反查，不写进深链接
  deepStrictEqual(r, { name: 'drama-workbench', id: 'dp x', ep: 140, stage: 'tts' });
  // 旧式 /vol/x/ep/y 仍能解析（老链接/书签不失效）
  deepStrictEqual(parseDramaRoute('#/drama/dp1/vol/3/ep/120/shots'),
    { name: 'drama-workbench', id: 'dp1', vol: 3, ep: 120, stage: 'shots' });
});

// ============ 2. 集状态过滤 ============
test('过滤：待出本 / 已出本 / 已成片 互斥且并集为全部', () => {
  const eps = [
    { idx: 1, text_status: 'draft', media_status: 'draft' },
    { idx: 2, text_status: 'scripted', media_status: 'draft' },
    { idx: 3, text_status: 'confirmed', media_status: 'shots_ready' },
    { idx: 4, text_status: 'scripted', media_status: 'voiced' },
    { idx: 5, text_status: 'confirmed', media_status: 'exported' },
  ];
  const buckets = eps.map(e => ({
    idx: e.idx,
    no_text: matchEpisodeFilter(e, 'no_text'),
    text_only: matchEpisodeFilter(e, 'text_only'),
    filmed: matchEpisodeFilter(e, 'filmed'),
  }));
  deepStrictEqual(buckets.map(b => b.no_text), [true, false, false, false, false]);
  deepStrictEqual(buckets.map(b => b.text_only), [false, true, true, false, false]);
  deepStrictEqual(buckets.map(b => b.filmed), [false, false, false, true, true]);
  for (const b of buckets) {
    strictEqual([b.no_text, b.text_only, b.filmed].filter(Boolean).length, 1, '每集恰属一类');
  }
  ok(eps.every(e => matchEpisodeFilter(e, 'all')));
});

test('过滤：兼容只有 status 的旧数据', () => {
  ok(matchEpisodeFilter({ status: 'composed' }, 'filmed'));
  ok(!matchEpisodeFilter({ status: 'scripted' }, 'filmed'));
  // 无 text_status 时不能判为「已出本」：保守归入待出本，避免误导
  ok(!matchEpisodeFilter({ status: 'scripted' }, 'text_only'));
  ok(matchEpisodeFilter({ status: 'scripted' }, 'no_text'));
});

test('进度标签：待出本 / 已出本 / 已成片', () => {
  strictEqual(episodeProgressMeta({ text_status: 'draft', media_status: 'draft' }).label, '待出本');
  strictEqual(episodeProgressMeta({ text_status: 'scripted', media_status: 'draft' }).label, '已出本');
  strictEqual(episodeProgressMeta({ text_status: 'scripted', media_status: 'voiced' }).label, '已成片');
});

// ============ 3. prompt 三段（可空容器） ============
test('prompt：后端未提供三段时全部为 null，不编造内容', () => {
  const v = resolvePromptView({ id: 1, scene_desc: '暴雨，少年跪在青石板上' });
  strictEqual(v.sections.length, 3);
  deepStrictEqual(v.sections.map(s => s.text), [null, null, null]);
  deepStrictEqual(v.sections.map(s => s.chars), [0, 0, 0]);
  strictEqual(v.hasAny, false);
  strictEqual(v.enGeneratedFromZh, false);
  deepStrictEqual(v.order, ['style_lock', 'content', 'negative']);
});

test('prompt：读 prompt.{style_lock,content,negative} 三段并统计字数', () => {
  const v = resolvePromptView({
    prompt: {
      style_lock: 'cinematic lighting, 2D chinese animation',
      content: '暴雨中少年跪在青石板上',
      negative: 'blurry, deformed hands',
    },
  });
  deepStrictEqual(v.sections.map(s => s.key), ['style_lock', 'content', 'negative']);
  strictEqual(v.sections[0].text, 'cinematic lighting, 2D chinese animation');
  strictEqual(v.sections[0].chars, 'cinematic lighting, 2D chinese animation'.length);
  strictEqual(v.sections[1].text, '暴雨中少年跪在青石板上');
  strictEqual(v.sections[2].text, 'blurry, deformed hands');
  strictEqual(v.sections[1].chars, '暴雨中少年跪在青石板上'.length);
  strictEqual(v.sections[2].label, '负向词');
  strictEqual(v.hasAny, true);
  strictEqual(v.enGeneratedFromZh, true);
});

test('prompt：content 回退到现有 image_prompt 字段', () => {
  const v = resolvePromptView({ image_prompt: '现有出图 prompt 全文' });
  strictEqual(v.sections[1].text, '现有出图 prompt 全文');
  strictEqual(v.sections[0].text, null);
  strictEqual(v.sections[2].text, null);
});

test('prompt：顶层平铺字段也能读到（兼容两种返回形态）', () => {
  const v = resolvePromptView({ style_lock: 'flat style', negative: 'flat neg' });
  strictEqual(v.sections[0].text, 'flat style');
  strictEqual(v.sections[2].text, 'flat neg');
});

test('prompt：空串与纯空白视为未提供', () => {
  const v = resolvePromptView({ prompt: { style_lock: '', content: '   ', negative: null } });
  deepStrictEqual(v.sections.map(s => s.text), [null, null, null]);
  strictEqual(v.hasAny, false);
});

test('prompt：中英对照参考独立解析，缺失为 null', () => {
  strictEqual(resolveContentEn({ prompt: { content_en: 'rain, boy kneeling' } }), 'rain, boy kneeling');
  strictEqual(resolveContentEn({ content_en: 'flat en' }), 'flat en');
  strictEqual(resolveContentEn({ prompt: { content: '只有中文' } }), null);
  strictEqual(resolveContentEn(null), null);
});

test('prompt：优先 prompt 对象，其次顶层同名（不串味）', () => {
  const v = resolvePromptView({
    prompt: { content: '对象里的中文' },
    content: '顶层的旧值',
  });
  strictEqual(v.sections[1].text, '对象里的中文');
});

// ============ 4. 后端契约：prompt_json + content_cn ============
test('契约：只给 prompt_json 也能解析出中文段（content_cn）', () => {
  const v = resolvePromptView({
    prompt_json: {
      style_lock: 'cinematic lighting, 2D chinese animation',
      content_cn: '暴雨中少年跪在青石板上',
      negative: 'blurry, deformed hands',
    },
  });
  strictEqual(v.sections[0].text, 'cinematic lighting, 2D chinese animation');
  strictEqual(v.sections[1].text, '暴雨中少年跪在青石板上');
  strictEqual(v.sections[1].chars, '暴雨中少年跪在青石板上'.length);
  strictEqual(v.sections[2].text, 'blurry, deformed hands');
  strictEqual(v.hasAny, true);
});

test('契约：prompt_json 优先于旧 prompt 容器', () => {
  const v = resolvePromptView({
    prompt_json: { content_cn: '新契约的中文' },
    prompt: { content: '旧容器的中文' },
  });
  strictEqual(v.sections[1].text, '新契约的中文');
});

test('契约：prompt_json 为空占位时不遮蔽 image_prompt 回退', () => {
  const v = resolvePromptView({
    prompt_json: { style_lock: '', content_cn: '', negative: '' },
    image_prompt: '现有出图 prompt 全文',
  });
  strictEqual(v.sections[1].text, '现有出图 prompt 全文');
  strictEqual(v.sections[0].text, null);
  strictEqual(v.sections[2].text, null);
});

test('契约：prompt_json 缺某段时逐字段回退到旧 prompt 容器', () => {
  const v = resolvePromptView({
    prompt_json: { content_cn: '新中文' },
    prompt: { style_lock: '旧风格锁', negative: '旧负向词' },
  });
  strictEqual(v.sections[0].text, '旧风格锁');
  strictEqual(v.sections[1].text, '新中文');
  strictEqual(v.sections[2].text, '旧负向词');
});

test('契约：content_cn 优先于 content（同名不同容器不串味）', () => {
  const v = resolvePromptView({
    prompt_json: { content_cn: 'content_cn 的值', content: 'content 的值' },
  });
  strictEqual(v.sections[1].text, 'content_cn 的值');
});

test('契约：prompt_json 暂无 content_en 键，英文对照保持 null（不编造）', () => {
  const v = resolvePromptView({
    prompt_json: { style_lock: 'style', content_cn: '中文', negative: 'neg' },
  });
  strictEqual(resolveContentEn({ prompt_json: { content_cn: '中文' } }), null);
  // 段内 content_en 存在时才读得到
  strictEqual(
    resolveContentEn({ prompt_json: { content_cn: '中文', content_en: 'rain, boy kneeling' } }),
    'rain, boy kneeling',
  );
  // 顶层 content_en 仍兼容
  strictEqual(resolveContentEn({ prompt_json: { content_cn: '中文' }, content_en: 'flat en' }), 'flat en');
  ok(v.sections.every(s => s.text), '三段都有值');
});

test('契约：prompt_json 不是对象时按没有处理', () => {
  for (const bad of ['string', 123, null, [1, 2]]) {
    const v = resolvePromptView({ prompt_json: bad, image_prompt: '回退值' });
    strictEqual(v.sections[1].text, '回退值');
  }
});

// ============ 5. 创建结果展示（W111 产品规则） ============
// --- mirror: describeCreation / creationDurationFromPayload ---
function describeCreation(resp) {
  const r = resp || {};
  const aspect = typeof r.aspect_ratio === 'string' && r.aspect_ratio.trim() ? r.aspect_ratio.trim() : null;
  let duration = null;
  const rawDur = r.duration_target_sec;
  if (rawDur != null && rawDur !== '') {
    const n = Number(rawDur);
    if (Number.isFinite(n) && n > 0) duration = Math.round(n);
  }
  const notesRaw = r.creation_notes;
  const notes = Array.isArray(notesRaw)
    ? notesRaw.filter(x => typeof x === 'string' && x.trim() !== '')
    : (typeof notesRaw === 'string' && notesRaw.trim() ? [notesRaw.trim()] : []);
  const parts = [];
  if (aspect) parts.push(`画幅 ${aspect}`);
  if (duration != null) parts.push(`单集 ${duration} 秒`);
  return { aspect, duration, notes, line: parts.length ? parts.join(' · ') : null };
}
function creationDurationFromPayload(raw) {
  const DEFAULT = 120, CAP = 120, MIN = 30;
  if (raw == null || raw === '') return DEFAULT;
  const n = Number(raw);
  if (!Number.isFinite(n)) return DEFAULT;
  return Math.max(MIN, Math.min(CAP, Math.round(n)));
}

test('创建响应带 9:16 / 120 时，展示 9:16 与 120', () => {
  const c = describeCreation({
    aspect_ratio: '9:16',
    duration_target_sec: 120,
    creation_notes: [
      '画幅已按产品形态锁定 9:16（灵感里推断出的画幅只作记录，不用于建项目）',
      '单集目标时长默认 120 秒（上限 120；可在项目设置里手动调大）',
    ],
  });
  strictEqual(c.aspect, '9:16');
  strictEqual(c.duration, 120);
  ok(c.line.includes('9:16'), `摘要应含画幅：${c.line}`);
  ok(c.line.includes('120'), `摘要应含时长：${c.line}`);
  strictEqual(c.notes.length, 2);
  ok(c.notes[0].includes('9:16'));
});

test('创建响应：推断值 16:9 不应被当成生效画幅（以响应为准）', () => {
  // 响应锁定 9:16，即使灵感卡 drama_payload 推断 16:9，展示也必须是响应值
  const c = describeCreation({ aspect_ratio: '9:16', duration_target_sec: 120 });
  strictEqual(c.aspect, '9:16');
  ok(c.line.includes('9:16') && !c.line.includes('16:9'));
});

test('创建响应缺字段（老后端 / 幂等分支）时安全回退，不报错', () => {
  // 幂等命中分支只回 aspect_ratio + creation_notes，没有 duration
  const idem = describeCreation({ aspect_ratio: '9:16', creation_notes: ['画幅已按产品形态锁定 9:16'] });
  strictEqual(idem.aspect, '9:16');
  strictEqual(idem.duration, null);
  ok(idem.line.includes('9:16'));
  ok(!idem.line.includes('单集'), '缺时长时摘要不应出现时长');

  // 老后端两个字段都没有
  for (const empty of [{}, null, undefined, { aspect_ratio: null, duration_target_sec: null }]) {
    const c = describeCreation(empty);
    strictEqual(c.aspect, null);
    strictEqual(c.duration, null);
    strictEqual(c.line, null);
    deepStrictEqual(c.notes, []);
  }
});

test('创建响应：脏值不崩（空串 / 非法时长 / notes 非数组）', () => {
  const c = describeCreation({ aspect_ratio: '  ', duration_target_sec: 'abc', creation_notes: '单条说明' });
  strictEqual(c.aspect, null);
  strictEqual(c.duration, null);
  deepStrictEqual(c.notes, ['单条说明']);

  const c2 = describeCreation({ aspect_ratio: '9:16', duration_target_sec: '120' });
  strictEqual(c2.duration, 120, '字符串数字应能解析');

  const c3 = describeCreation({ duration_target_sec: 0 });
  strictEqual(c3.duration, null, '0 视为未提供');
});

// --- mirror: durationRisk ---
const MODEL_STABLE_DURATION_SEC = 120;
const DURATION_TOLERANCE_PCT = 10;
function durationRisk(sec) {
  const base = '当前剧本模型稳定产出约 120 秒；设置更长可能触发时长自检、连续失败。需要更长建议先换更强的剧本模型。';
  const n = Number(sec);
  const over = Number.isFinite(n) && n > MODEL_STABLE_DURATION_SEC;
  if (!over) return { over: false, gapPct: 0, base, warn: '', afterCreate: null };
  const gap = Math.round(((n - MODEL_STABLE_DURATION_SEC) / n) * 100);
  return {
    over: true, gapPct: gap, base,
    warn: `预计会被拦：模型产出约 ${MODEL_STABLE_DURATION_SEC} 秒，缺口 ${gap}% 超过 ${DURATION_TOLERANCE_PCT}% 容忍度`,
    afterCreate: (s) => `已按 ${s} 秒创建；若剧本阶段连续失败，请把目标时长调回 ${MODEL_STABLE_DURATION_SEC} 秒或换模型`,
  };
}

test('时长提示：≤120 为普通文案、无警告、不提醒', () => {
  for (const v of [30, 90, 120]) {
    const r = durationRisk(v);
    strictEqual(r.over, false, `${v} 秒不应触发警告`);
    strictEqual(r.gapPct, 0);
    strictEqual(r.warn, '');
    strictEqual(r.afterCreate, null);
    ok(r.base.includes('稳定产出约 120 秒'), '常驻说明应提及模型稳定产出');
    ok(r.base.includes('换更强的剧本模型'));
  }
});

test('时长提示：>120 追加警告文案与缺口百分比', () => {
  const r = durationRisk(240);
  strictEqual(r.over, true);
  strictEqual(r.gapPct, 50, '(240-120)/240 = 50%');
  ok(r.warn.includes('预计会被拦'), r.warn);
  ok(r.warn.includes('缺口 50%'), r.warn);
  ok(r.warn.includes('超过 10% 容忍度'), r.warn);
  ok(r.base === durationRisk(90).base, '常驻文案不变，只追加警告');
});

test('时长提示：缺口口径与后端 deviation 一致（(target-actual)/target）', () => {
  strictEqual(durationRisk(150).gapPct, 20);   // 30/150
  strictEqual(durationRisk(133).gapPct, 10);   // 13/133 ≈ 9.8% → 10
  strictEqual(durationRisk(121).gapPct, 1);    // 1/121 ≈ 0.8% → 1
  strictEqual(durationRisk(600).gapPct, 80);   // 480/600
});

test('时长提示：提交不被阻断（afterCreate 只提示不拦截）', () => {
  const r = durationRisk(240);
  strictEqual(typeof r.afterCreate, 'function');
  const msg = r.afterCreate(240);
  ok(msg.includes('已按 240 秒创建'), msg);
  ok(msg.includes('调回 120 秒'), msg);
  ok(msg.includes('换模型'), msg);
  // 非阻断：risk 本身不产生任何"禁止提交"信号，over=true 仍可创建
  strictEqual(r.over, true);
});

test('时长提示：非法值不触发警告', () => {
  for (const bad of [NaN, 'abc', null, undefined, '']) {
    strictEqual(durationRisk(bad).over, false);
  }
});

test('灵感导入时长预填：默认 120、封顶 120、下限 30', () => {
  strictEqual(creationDurationFromPayload(null), 120);
  strictEqual(creationDurationFromPayload(''), 120);
  strictEqual(creationDurationFromPayload('abc'), 120);
  strictEqual(creationDurationFromPayload(90), 90);
  strictEqual(creationDurationFromPayload(300), 120, '推断值超过上限时封顶');
  strictEqual(creationDurationFromPayload(10), 30, '低于下限时抬到 30');
  strictEqual(creationDurationFromPayload('150'), 120);
});
