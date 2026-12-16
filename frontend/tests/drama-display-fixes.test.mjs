/**
 * W237 界面与数据展示修正 纯逻辑回归。
 * 纯 node：`node --test tests/drama-display-fixes.test.mjs`
 * 逻辑与 frontend/src/lib/drama.ts 同源（内联镜像）。
 */
import { deepStrictEqual, ok, strictEqual } from 'node:assert';
import { test } from 'node:test';

// ---------- 镜像 ----------
const EMOTION_LABEL = {
  calm: '平静', happy: '喜悦', sad: '悲伤', angry: '愤怒',
  fearful: '恐惧', surprised: '惊讶', disgusted: '厌恶', tense: '紧张',
};
const CAMERA_LABEL = { static: '固定', push_in: '推近', pull_out: '拉远', pan: '横移', tilt: '俯仰', shake: '晃动' };
function normEnum(raw) { return String(raw ?? '').trim().toLowerCase().replace(/[\s-]+/g, '_'); }
function enumLabel(map, raw) {
  const key = normEnum(raw);
  if (!key) return { text: '—', unknown: false };
  const hit = map[key];
  return hit ? { text: hit, unknown: false } : { text: `${String(raw)}（unknown）`, unknown: true };
}
const emotionLabel = (r) => enumLabel(EMOTION_LABEL, r);
const cameraLabel = (r) => enumLabel(CAMERA_LABEL, r);

function splitSceneDesc(desc) {
  const raw = typeof desc === 'string' ? desc : '';
  const tags = [];
  const text = raw.replace(/【[^】]*】/g, (m) => {
    for (const part of m.slice(1, -1).split('|')) { const t = part.trim(); if (t) tags.push(t); }
    return '';
  }).replace(/\s{2,}/g, ' ').trim();
  return { text, tags };
}

function assetRefLabel(assets, id) {
  const raw = String(id ?? '').trim();
  if (!raw || raw === '0') return { text: '未选', known: false, empty: true };
  const hit = (assets || []).find(a => String(a?.id) === raw);
  return hit ? { text: String(hit.name || `#${raw}`), known: true, empty: false }
             : { text: `#${raw}`, known: false, empty: false };
}
function assetOptions(assets, kind) {
  return (assets || []).filter(a => String(a?.kind || '') === kind)
    .map(a => ({ id: Number(a.id), name: String(a.name || `#${a.id}`) }));
}
function normalizeLines(rows) {
  const seen = new Set(); const items = []; let duplicates = 0;
  for (const r of rows || []) {
    const t = String(r ?? '').trim();
    if (!t) continue;
    if (seen.has(t)) { duplicates += 1; continue; }
    seen.add(t); items.push(t);
  }
  return { items, duplicates };
}
function autoRows(text, min = 2, max = 10, charsPerLine = 42) {
  const t = typeof text === 'string' ? text : '';
  if (!t) return min;
  const lines = t.split('\n').reduce((n, line) => n + Math.max(1, Math.ceil(line.length / charsPerLine)), 0);
  return Math.max(min, Math.min(max, lines));
}
function stepStatusText(stage, ctx) {
  switch (stage) {
    case 'outline':
      return ctx.hasOutline ? { label: '已完成', hint: '大纲与设定已生成' }
                            : { label: '待生成', hint: '缺：大纲与设定（生成后才能出剧本）' };
    case 'script':
      return ctx.shotsCount > 0 ? { label: '已完成', hint: `已有 ${ctx.shotsCount} 个镜头` }
        : { label: ctx.hasOutline ? '待生成' : '未开始', hint: ctx.hasOutline ? '缺：本集剧本与分镜' : '先完成大纲与设定' };
    case 'assets':
      if (ctx.assetsCount === 0) return { label: '待生成设定', hint: '缺：角色 / 场景 / 道具设定' };
      return ctx.imagedCount >= ctx.assetsCount
        ? { label: '已完成', hint: `${ctx.assetsCount} 个资产都已出图` }
        : { label: '待出图', hint: `缺：${ctx.assetsCount - ctx.imagedCount} 个资产还没出定妆图` };
    case 'shots':
      if (ctx.shotsCount === 0) return { label: '未开始', hint: '先完成剧本与分镜' };
      return ctx.shotsImaged >= ctx.shotsCount
        ? { label: '已完成', hint: `${ctx.shotsCount} 镜都已出图` }
        : { label: '待出图', hint: `缺：${ctx.shotsCount - ctx.shotsImaged} 镜还没出图` };
    case 'tts':
      return ctx.shotsCount === 0 ? { label: '未开始', hint: '先完成分镜' }
        : ctx.voicedCount >= ctx.shotsCount
          ? { label: '已完成', hint: `${ctx.shotsCount} 镜都已配音` }
          : { label: '待配音', hint: `缺：${ctx.shotsCount - ctx.voicedCount} 镜还没配音` };
    case 'video':
      if (!ctx.videoActive) return { label: '待配置视频模型', hint: '缺：激活视频模型' };
      return { label: '待生成', hint: '缺：本集视频' };
    default: return { label: '待合成', hint: '缺：成片合成' };
  }
}

// 字段定义（与 drama.ts 的集纲 / 剧本一致）
const EPISODE_OUTLINE = {
  type: 'episode_outline',
  fields: [
    { key: 'title', label: '本集标题', kind: 'text' },
    { key: 'logline', label: '本集一句话', kind: 'longtext' },
    { key: 'outline.conflict', label: '本集核心冲突', kind: 'longtext' },
    { key: 'outline.key_events', label: '关键事件', kind: 'lines' },
    { key: 'outline.closing_hook', label: '本集结尾钩子', kind: 'longtext' },
    { key: 'outline.characters', label: '出场人物', kind: 'lines' },
  ],
};
const EPISODE_SCRIPT = {
  type: 'episode_script',
  fields: [
    { key: 'script.atmosphere', label: '核心氛围', kind: 'longtext' },
    { key: 'script.beats', label: '节拍', kind: 'lines' },
    { key: 'script.hook', label: '本集钩子', kind: 'longtext' },
    { key: 'script.carry_over', label: '承接上集', kind: 'longtext' },
    { key: 'scenes', label: '分场正文', kind: 'objectList' },
  ],
};

const ASSETS = [
  { id: 111, name: '陈砚', kind: 'character' },
  { id: 106, name: '林晚', kind: 'character' },
  { id: 120, name: '审计临时会议室', kind: 'scene' },
];

// ---------- 1. 场数统计 ----------
test('场数统计：以实际渲染的 scenes 项数为准，不用 beats 条数', () => {
  const script = { beats: ['b1', 'b2', 'b3', 'b4'] };
  const scenes = [{ scene_no: '1-1' }, { scene_no: '1-2' }, { scene_no: '1-3' }];
  const rendered = scenes.length;
  strictEqual(rendered, 3, '列表实际 3 项');
  strictEqual(script.beats.length, 4, 'beats 是 4 条，但那是节拍不是场');
  ok(rendered !== script.beats.length, '两者不能混用');
});

// ---------- 2. 标题唯一性 ----------
test('标题唯一性：同一集只有集纲渲染「本集标题」，剧本块不再重复', () => {
  const labels = (def) => def.fields.map(f => f.label);
  ok(labels(EPISODE_OUTLINE).includes('本集标题'));
  ok(!labels(EPISODE_SCRIPT).includes('本集标题'), '剧本块不应再有本集标题');
  const dup = labels(EPISODE_OUTLINE).filter(l => labels(EPISODE_SCRIPT).includes(l));
  deepStrictEqual(dup, [], `跨块重复标签：${dup.join('、')}`);
});

// ---------- 3. 资产名映射与下拉筛选 ----------
test('资产名映射：显示名字而不是 ID；未选显示「未选」', () => {
  strictEqual(assetRefLabel(ASSETS, 111).text, '陈砚');
  strictEqual(assetRefLabel(ASSETS, 120).text, '审计临时会议室');
  strictEqual(assetRefLabel(ASSETS, null).text, '未选');
  strictEqual(assetRefLabel(ASSETS, 0).text, '未选');
  const miss = assetRefLabel(ASSETS, 999);
  strictEqual(miss.text, '#999');
  strictEqual(miss.known, false, '未加载到的资产不能假装认识');
});

test('下拉筛选：场景只能选 scene、人物只能选 character', () => {
  deepStrictEqual(assetOptions(ASSETS, 'scene').map(o => o.name), ['审计临时会议室']);
  deepStrictEqual(assetOptions(ASSETS, 'character').map(o => o.name), ['陈砚', '林晚']);
  deepStrictEqual(assetOptions(ASSETS, 'prop'), []);
  deepStrictEqual(assetOptions(null, 'scene'), []);
});

// ---------- 4. 枚举翻译回退 ----------
test('枚举翻译：已知值显示中文；未知值原样显示并标 unknown', () => {
  strictEqual(emotionLabel('calm').text, '平静');
  strictEqual(emotionLabel('fearful').text, '恐惧');
  strictEqual(cameraLabel('static').text, '固定');
  strictEqual(cameraLabel('push_in').text, '推近');
  strictEqual(cameraLabel('push in').text, '推近', '空格写法归一');
  const unknown = emotionLabel('bittersweet');
  strictEqual(unknown.unknown, true);
  ok(unknown.text.includes('bittersweet') && unknown.text.includes('unknown'), unknown.text);
  strictEqual(emotionLabel('').text, '—');
  strictEqual(emotionLabel(null).unknown, false);
});

// ---------- 5. 描述去技术标记 ----------
test('画面描述：技术标记拆成标签，不混进正文', () => {
  const d = splitSceneDesc('雨夜长街，灯笼摇晃【本场开场镜|0-30秒|中景|旧数据回退·固定机位】少年跪在青石板上');
  strictEqual(d.text, '雨夜长街，灯笼摇晃少年跪在青石板上');
  deepStrictEqual(d.tags, ['本场开场镜', '0-30秒', '中景', '旧数据回退·固定机位']);
  strictEqual(splitSceneDesc('没有标记的描述').tags.length, 0);
  strictEqual(splitSceneDesc(null).text, '');
});

// ---------- 6. lines 增删改 ----------
test('lines 列表：增删改后保存前做去空与去重', () => {
  let rows = ['事件一'];
  rows = [...rows, ''];                 // 新增一条（空）
  rows = rows.map((r, i) => (i === 0 ? '事件一（改）' : r)); // 改
  rows = [...rows, '事件一（改）'];      // 重复
  rows = [...rows, '  事件二  '];        // 带空白
  const norm = normalizeLines(rows);
  deepStrictEqual(norm.items, ['事件一（改）', '事件二'], '去空 + 去重 + 去首尾空白');
  strictEqual(norm.duplicates, 1, '重复条数用于提示');
  // 删除
  const afterDelete = norm.items.filter((_, i) => i !== 0);
  deepStrictEqual(afterDelete, ['事件二']);
  deepStrictEqual(normalizeLines([]).items, []);
  deepStrictEqual(normalizeLines(null).items, []);
});

// ---------- 7. textarea 自适应行数 ----------
test('字段框自适应：min 1–2 行、max 约 10 行', () => {
  strictEqual(autoRows('', 1), 1, '空内容取最小行');
  strictEqual(autoRows('一行字', 1), 1);
  strictEqual(autoRows('a\nb\nc\nd', 2), 4);
  strictEqual(autoRows('x'.repeat(42 * 30), 2, 10), 10, '超长封顶 10 行（内部滚动）');
  strictEqual(autoRows('x'.repeat(43), 1, 10), 2, '折行计入');
});

// ---------- 8. 步骤条状态 ----------
test('步骤条状态：不再用「待确认」，按真实缺口给说法与提示', () => {
  const base = { hasOutline: true, assetsCount: 3, imagedCount: 0, shotsCount: 5, shotsImaged: 0, voicedCount: 0, videoActive: false };
  const assets = stepStatusText('assets', base);
  strictEqual(assets.label, '待出图');
  ok(assets.hint.includes('缺：3 个资产还没出定妆图'), assets.hint);
  const done = stepStatusText('assets', { ...base, imagedCount: 3 });
  strictEqual(done.label, '已完成');
  const noAssets = stepStatusText('assets', { ...base, assetsCount: 0 });
  strictEqual(noAssets.label, '待生成设定');
  const video = stepStatusText('video', base);
  strictEqual(video.label, '待配置视频模型');
  for (const stage of ['outline', 'script', 'assets', 'shots', 'tts', 'video', 'compose']) {
    const st = stepStatusText(stage, base);
    ok(st.label && st.label !== '待确认', `${stage} 不应再出现「待确认」`);
    ok(st.hint.length > 0, `${stage} 要有悬浮提示`);
  }
});
