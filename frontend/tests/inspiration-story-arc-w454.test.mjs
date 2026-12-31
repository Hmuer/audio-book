/**
 * W454 灵感内容质量规范 · 前端展示（W452 §3 / §6.2）。
 * 纯 node：`node --test tests/inspiration-story-arc-w454.test.mjs`
 *
 * 直接 transpile 真实的 src/lib/inspiration.ts 来测纯函数（不另维护一份镜像）：
 * - stripHtmlTags：旧库 <a>掌心</a> 展示层剥离；
 * - story_arc 归一化 / 空态 / 集数区间；
 * - payload 公开字段白名单（inference_notes/_qa 等内部键永不进正文）；
 * - inference_notes 中文标签化与正文英文键名替换；
 * - 组件源码接线：说明面板、阶段表/卡片、默认收起的内部折叠区。
 */
import { deepStrictEqual, match, ok, strictEqual } from 'node:assert';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';

const require = createRequire(import.meta.url);
const ts = require('typescript');

const LIB_URL = new URL('../src/lib/inspiration.ts', import.meta.url);
const DETAIL_URL = new URL('../src/components/InspirationDetailPage.tsx', import.meta.url);
const RICH_URL = new URL('../src/components/InspirationRichText.tsx', import.meta.url);
const read = u => readFileSync(u, 'utf8');

function loadTsModule(url) {
  const source = readFileSync(url, 'utf8');
  const js = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
  }).outputText;
  // inspiration.ts 的 ./api 是 import type，编译后不应有任何运行时依赖
  if (/\brequire\(/.test(js)) throw new Error(`unexpected runtime require in ${url}`);
  const mod = { exports: {} };
  new Function('exports', 'module', js)(mod.exports, mod);
  return mod.exports;
}

const lib = loadTsModule(LIB_URL);
const {
  NOVEL_PAYLOAD_PUBLIC_FIELDS, DRAMA_PAYLOAD_PUBLIC_FIELDS,
  normalizeStoryArc, storyArcHasContent, storyArcRangeLabel, stripHtmlTags,
  payloadExtraRows, humanizeInferenceText, collectInferenceNotes, parseInferenceNotes,
} = lib;

const detailSrc = read(DETAIL_URL);
const richSrc = read(RICH_URL);
const libSrc = read(LIB_URL);
const sliceBetween = (src, start, end) => {
  const a = src.indexOf(start);
  const b = src.indexOf(end, a);
  if (a < 0 || b < 0) throw new Error(`slice markers not found: ${start} .. ${end}`);
  return src.slice(a, b);
};
const extraRowsSrc = sliceBetween(detailSrc, 'function ExtraRows(', '/** 长线目标：阶段表');
const storyArcSrc = sliceBetween(detailSrc, '/** 长线目标：阶段表', 'function InferenceNotesDetails(');
const inferenceSrc = sliceBetween(detailSrc, 'function InferenceNotesDetails(', 'const PROTAGONIST_FIELDS');

// ================= 1. 旧库 HTML 标签展示层兜底 =================
test('W454-1 stripHtmlTags：剥离旧库 HTML，保留普通文本与占位符 token', () => {
  strictEqual(stripHtmlTags('<a>掌心</a>'), '掌心');
  strictEqual(stripHtmlTags('前<a href="/x" target="_blank">掌心</a>后'), '前掌心后');
  strictEqual(stripHtmlTags('<b>粗</b>体<br/>换行'), '粗体换行');
  strictEqual(stripHtmlTags('<!-- hidden -->正文'), '正文');
  strictEqual(stripHtmlTags('<a>掌心</a> {{P1}}'), '掌心 {{P1}}');
  strictEqual(stripHtmlTags('a < b 且 c > d'), 'a < b 且 c > d', '非标签的尖括号不误删');
  strictEqual(stripHtmlTags(null), '');

  // 展示层：先剥离再切占位符，chip 逻辑保留
  ok(/const raw = stripHtmlTags\(text\);/.test(richSrc));
  ok(richSrc.indexOf('stripHtmlTags(text)') < richSrc.indexOf('splitPlaceholderText(raw'), '先剥离标签再切 token');
  ok(/data-name-chip/.test(richSrc), '占位符 chip 逻辑仍在');
  ok(/import \{ stripHtmlTags \} from '@\/lib\/inspiration';/.test(richSrc));
});

// ================= 2. story_arc 类型/归一化/空态 =================
test('W454-2 story_arc：类型、归一化、空态与集数区间', () => {
  ok(/export interface InspirationStoryArc\b/.test(libSrc));
  ok(/export interface InspirationStoryArcStage\b/.test(libSrc));
  ok(/export interface InspirationStoryArcField \{[\s\S]*?story_arc\?: InspirationStoryArc \| string \| null;/.test(libSrc));

  const raw = {
    endgame_goal: ' 夺回署名  ',
    stakes: '失去摊位',
    stages: [
      { range: '1-8', goal: '守住摊位', opponent_move: '封摊', cost: '当工具', turn: '名签指向旧案' },
      { range: '', goal: '', opponent_move: '', cost: '', turn: '' },
    ],
    escalation: '手段升级',
    why_this_length: '四阶段共 52 集',
    inference_notes: '内部键不应进入 story_arc',
    _qa: { verdict: 'ok' },
  };
  const arc = normalizeStoryArc(raw);
  deepStrictEqual(arc, {
    endgame_goal: '夺回署名',
    stakes: '失去摊位',
    stages: [{ range: '1-8', goal: '守住摊位', opponent_move: '封摊', cost: '当工具', turn: '名签指向旧案' }],
    escalation: '手段升级',
    why_this_length: '四阶段共 52 集',
  });
  ok(!('inference_notes' in arc) && !('_qa' in arc), '只保留协议字段');
  deepStrictEqual(normalizeStoryArc(JSON.stringify(raw)), arc, 'JSON 字符串同样可解析');

  const empty = normalizeStoryArc({});
  deepStrictEqual(empty, { endgame_goal: '', stakes: '', stages: [], escalation: '', why_this_length: '' });
  strictEqual(storyArcHasContent(empty), false, '旧条目空对象 → 不显示长线目标');
  strictEqual(storyArcHasContent(normalizeStoryArc({ endgame_goal: '目标' })), true);
  strictEqual(storyArcHasContent(normalizeStoryArc({ stages: [{ goal: '阶段目标' }] })), true);
  strictEqual(storyArcHasContent(normalizeStoryArc({ stages: [{ range: '', goal: '' }] })), false, '空阶段不算内容');
  strictEqual(storyArcHasContent(normalizeStoryArc(null)), false);
  deepStrictEqual(normalizeStoryArc('not json'), empty);
  deepStrictEqual(normalizeStoryArc([1, 2]), empty);

  strictEqual(storyArcRangeLabel('1-8'), '1–8 集');
  strictEqual(storyArcRangeLabel('9-20'), '9–20 集');
  strictEqual(storyArcRangeLabel('1 至 8'), '1–8 集');
  strictEqual(storyArcRangeLabel('3'), '3 集');
  strictEqual(storyArcRangeLabel('1–8 集'), '1–8 集');
  strictEqual(storyArcRangeLabel(''), '—');
});

// ================= 3. payload 白名单 =================
test('W454-3 payload：白名单 + 中文标签，内部键不进正文', () => {
  deepStrictEqual(NOVEL_PAYLOAD_PUBLIC_FIELDS.map(f => f.key), [
    'audience', 'genre', 'subgenre', 'theme', 'notes', 'target_chapters', 'words_per_chapter',
  ]);
  deepStrictEqual(DRAMA_PAYLOAD_PUBLIC_FIELDS.map(f => f.key), [
    'style', 'episodes_target', 'duration_target_sec', 'aspect_ratio', 'visual_refs',
  ]);
  ok(NOVEL_PAYLOAD_PUBLIC_FIELDS.every(f => /[\u4e00-\u9fff]/.test(f.label)), '小说公开字段均有中文标签');
  ok(DRAMA_PAYLOAD_PUBLIC_FIELDS.every(f => /[\u4e00-\u9fff]/.test(f.label)), '漫剧公开字段均有中文标签');

  const payload = {
    audience: 'female', genre: '现代言情', subgenre: '女强', theme: '主题正文',
    notes: '补充', target_chapters: 60, words_per_chapter: 2200,
    inference_notes: '内部推断：episodes_target 52',
    inference_missing: true,
    inference_missing_fields: ['episodes_target'],
    _qa: { verdict: 'passed' },
    _voice: '快节奏',
    selling_points: '未知键不应泄漏',
  };
  const rows = payloadExtraRows(payload, NOVEL_PAYLOAD_PUBLIC_FIELDS, ['audience', 'genre']);
  deepStrictEqual(rows.map(r => r.key), ['subgenre', 'theme', 'notes', 'target_chapters', 'words_per_chapter']);
  ok(rows.every(r => /[\u4e00-\u9fff]/.test(r.label)), '附加行使用中文标签');
  const allText = rows.map(r => `${r.key} ${r.label} ${String(r.value)}`).join('\n');
  ok(!/inference_notes|inference_missing|_qa|_voice|selling_points/.test(allText), '白名单外字段绝不产出');
  deepStrictEqual(payloadExtraRows(payload, NOVEL_PAYLOAD_PUBLIC_FIELDS, NOVEL_PAYLOAD_PUBLIC_FIELDS.map(f => f.key)), [], '固定行已展示的字不再重复');
  deepStrictEqual(payloadExtraRows({ ...payload, notes: '' }, NOVEL_PAYLOAD_PUBLIC_FIELDS, ['audience', 'genre', 'subgenre', 'theme', 'target_chapters', 'words_per_chapter']), [], '空值不产出');

  // 组件接线：ExtraRows 用白名单 helper，不再 label={k} 直出英文键
  ok(/payloadExtraRows\(obj, fields, knownKeys\)/.test(extraRowsSrc));
  ok(!/label=\{k\}/.test(extraRowsSrc), '不直接把对象 key 当 label');
  ok(/<ExtraRows obj=\{novelPayload\} fields=\{NOVEL_PAYLOAD_PUBLIC_FIELDS\}/.test(detailSrc));
  ok(/<ExtraRows obj=\{dramaPayload\} fields=\{DRAMA_PAYLOAD_PUBLIC_FIELDS\}/.test(detailSrc));
  ok(/function ExtraRows\(\{ obj, fields, knownKeys, ctx \}/.test(detailSrc));
});

// ================= 4. 长线目标 UI =================
test('W454-4 长线目标：阶段六列表 + 窄屏卡片 + 旧条目隐藏', () => {
  ok(/<StoryArcPanel arc=\{storyArc\} ctx=\{richCtx\} \/>/.test(detailSrc));
  ok(/const storyArc = normalizeStoryArc\(\(d as InspirationStoryArcField\)\.story_arc\);/.test(detailSrc));
  const arcRenderAt = detailSrc.indexOf('<StoryArcPanel');
  ok(detailSrc.indexOf('title="选题卡"') < arcRenderAt);
  ok(arcRenderAt < detailSrc.indexOf('title="小说可执行信息"'), '长线目标在选题卡之后、payload 之前');

  ok(/if \(!storyArcHasContent\(arc\)\) return null;/.test(storyArcSrc), '旧条目 story_arc 为空不渲染');
  ok(/<SectionPanel title="长线目标">/.test(storyArcSrc));
  for (const label of ['终局目标', '失败代价', '升级链', '篇幅依据']) {
    ok(storyArcSrc.includes(`label="${label}"`), `缺少字段标签：${label}`);
  }
  for (const header of ['阶段', '集数区间', '目标', '对手手段', '代价', '转折']) {
    ok(new RegExp(`>${header}</th>`).test(storyArcSrc), `表格缺少列：${header}`);
  }
  ok(/<table[^>]*data-story-arc-table/.test(storyArcSrc));
  ok(/data-story-arc-table-wrap/.test(storyArcSrc) && /overflow-x-auto/.test(storyArcSrc), '宽表容器可兜底横滚');
  ok(/data-story-arc-cards/.test(storyArcSrc), '窄屏阶段卡');
  ok(/hidden min-\[1400px\]:block/.test(storyArcSrc), '1440 显示表格');
  ok(/min-\[1400px\]:hidden/.test(storyArcSrc), '窄屏隐藏表格、显示卡片');
  ok(/storyArcRangeLabel\(s\.range\)/.test(storyArcSrc));
  for (const field of ['s.goal', 's.opponent_move', 's.cost', 's.turn']) {
    ok(storyArcSrc.includes(field), `阶段内容缺少 ${field}`);
  }
  ok(/InspirationRichText/.test(storyArcSrc), '长线目标文本继续走占位符/HTML 兜底渲染');
  ok(!/#[0-9a-fA-F]{3,8}\b/.test(storyArcSrc), '不写死十六进制颜色');
});

// ================= 5. 推断依据（内部） =================
test('W454-5 inference_notes：中文标签化、正文去英文键、默认收起', () => {
  const sample = [
    'episodes_target：本格为短剧×现代言情，按快节奏取 52 集；top20 换手率 0.225。',
    'duration_target_sec：竖屏通勤，取 100 秒。',
    'style：选择柔光唯美。',
    '题材对应：genre_major 现代言情对应 L2 主题，genre_minor 取女强。',
    'novel target_chapters/words_per_chapter：配套小说 60 章，单章 2200 字。',
    '反重复说明：能力来源换为花材急救。',
  ].join('\n');
  const rows = parseInferenceNotes(sample);
  deepStrictEqual(rows.map(r => r.label), [
    '目标集数', '单集时长', '视觉风格', '题材对应', '小说章数与单章字数', '反重复说明',
  ]);
  const visible = rows.map(r => `${r.label}\n${r.text}`).join('\n');
  ok(!/episodes_target|duration_target_sec|genre_major|genre_minor|target_chapters|words_per_chapter|top20|inference_notes/.test(visible), '展开文案不裸英文键名');
  ok(visible.includes('前 20 名') && visible.includes('一级题材') && visible.includes('小说'), '已知术语转中文');
  ok(rows[0].text.includes('52 集') && rows[4].text.includes('2200 字'), '数字与口径不变');
  match(rows[0].text, /短剧×现代言情/);

  // 真实旧库两种写法：key=value：…（item 54）与 key：…（item 55/56）；不能丢数值
  const realOld = [
    'episodes_target=48：形态为漫剧，取 48 集中段便于试错。',
    'duration_target_sec=90：拆偶两拍完整呈现，取 90 秒。',
    'novel_payload：target_chapters=90、words_per_chapter=2600——按三拍折章。',
    'genre_major/genre_minor：该格 genre_l1 标为「L2 主题」、genre_l2 为「古代」，取古代言情/女强。',
    'scores 依据：给 heat 62；给 competition 35；给 gap 82；给 feasibility 86；total=round(0.35*62+0.30*82+0.20*(100-35)+0.15*86)=72。',
  ].join('\n');
  const realRows = parseInferenceNotes(realOld);
  deepStrictEqual(realRows.map(r => r.label), [
    '目标集数（48）', '单集时长（90）', '小说章数与单章字数', '题材对应', '评分依据',
  ]);
  const realVisible = realRows.map(r => `${r.label}\n${r.text}`).join('\n');
  ok(realVisible.includes('48') && realVisible.includes('90') && realVisible.includes('2600'), 'key=value 的数值不丢');
  ok(!/episodes_target|duration_target_sec|target_chapters|words_per_chapter|genre_major|genre_minor|genre_l1|genre_l2|novel_payload|scores|heat|competition|gap|feasibility|total|round/.test(realVisible), '真实旧数据的英文键/指标名也转中文');

  strictEqual(humanizeInferenceText('episodes_target 与 style 及 top20'), '目标集数 与 视觉风格 及 前 20 名');
  deepStrictEqual(parseInferenceNotes(''), []);
  deepStrictEqual(parseInferenceNotes('只有一段没有冒号的说明'), [{ label: '推断说明', text: '只有一段没有冒号的说明' }]);

  strictEqual(collectInferenceNotes([{ inference_notes: 'A' }, { inference_notes: 'A' }]), 'A', '重复备注去重');
  strictEqual(collectInferenceNotes([{ inference_notes: '漫剧依据' }, { inference_notes: '小说依据' }]), '漫剧依据\n\n小说依据', '漫剧优先、保留小说');
  strictEqual(collectInferenceNotes([{}, { inference_notes: '  ' }]), '');

  // 组件接线：默认收起（details 无 open 属性），展开才挂载正文 → 默认 DOM 无内部备注
  ok(/<details[\s\S]*?data-inference-notes/.test(inferenceSrc));
  ok(!/<details[^>]*\bopen\b/.test(inferenceSrc), '不得默认展开');
  ok(inferenceSrc.includes('推断依据（内部）'));
  ok(/onToggle=\{e => setOpen\(e\.currentTarget\.open\)\}/.test(inferenceSrc));
  ok(/\{open && \(/.test(inferenceSrc), '收起时不挂载内部备注');
  ok(/parseInferenceNotes\(notes\)/.test(inferenceSrc));
  ok(/data-inference-note-row/.test(inferenceSrc));
  ok(/<InferenceNotesDetails notes=\{inferenceNotes\} ctx=\{richCtx\} \/>/.test(detailSrc));
  ok(/const inferenceNotes = collectInferenceNotes\(\[dramaPayload, novelPayload\]\);/.test(detailSrc));
  const genInfoAt = detailSrc.indexOf('title="生成信息"');
  ok(genInfoAt >= 0 && detailSrc.indexOf('<InferenceNotesDetails') > genInfoAt, '只放在生成信息面板内');
  ok(!/#[0-9a-fA-F]{3,8}\b/.test(inferenceSrc), '不写死十六进制颜色');
});

// ================= 6. 类型与组件集成总检查 =================
test('W454-6 类型/展示兜底/新面板接线完整，不碰后端与其它页面', () => {
  ok(/story_arc\?: InspirationStoryArc \| string \| null;/.test(libSrc));
  ok(/normalizeStoryArc/.test(libSrc) && /stripHtmlTags/.test(libSrc));
  ok(/stripHtmlTags/.test(richSrc));
  ok(/<details/.test(inferenceSrc) && /'use client';/.test(detailSrc));
  ok(/function StoryArcPanel/.test(detailSrc) && /function InferenceNotesDetails/.test(detailSrc));
});
