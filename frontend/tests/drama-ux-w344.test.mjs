/**
 * W344 六条界面问题（前端）· 纯逻辑 + 源码契约回归。
 * 纯 node：`node --test tests/drama-ux-w344.test.mjs`
 */
import { deepStrictEqual, ok, strictEqual } from 'node:assert';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

const PAGE = new URL('../src/components/DramaWorkbenchPage.tsx', import.meta.url);
const LIB = new URL('../src/lib/drama.ts', import.meta.url);
const OVERVIEW = new URL('../src/components/DramaSeasonOverview.tsx', import.meta.url);
const read = u => readFileSync(u, 'utf8');

// ---------------- 镜像：episodeDisplayTitle ----------------
function episodeDisplayTitle(title, idx) {
  const n = Number(idx) || 0;
  const raw = String(title ?? '').trim();
  const isPlaceholder = !raw || /^第\s*\d+\s*集$/.test(raw);
  if (isPlaceholder) return `第 ${n || '?'} 集（未命名）`;
  return raw;
}

// ---------------- 镜像：overviewProgressLabel ----------------
function overviewProgressLabel(textState, mediaState) {
  const t = String(textState || '');
  const m = String(mediaState || '');
  if (m === 'ready' || m === 'composed') return '已生成';
  if (m === 'partial' || m === 'failed' || m === 'blocked' || t === 'degraded' || t === 'failed') return '待重生成';
  if (t === 'ready' || t === 'scripted') return '已生成';
  if (!t && !m) return '';
  if (t === 'not_started' || t === 'paused' || t === 'draft') return '未生成';
  return '';
}

// ---------------- 镜像：overview 失败归属 ----------------
function overviewFailure(ep) {
  const f = (ep.failure && typeof ep.failure === 'object') ? ep.failure : null;
  const stalled = String(ep.stalled_at_episode || '');
  const epError = String(ep.error || '').trim();
  const failed = String(ep.status || '') === 'failed';
  // W360：failed 集以集级 error 为准，不被季游标覆盖
  if (failed && epError) return { phase: f ? f.phase : null, reason: epError, since: f ? f.since : null };
  return f && (!stalled || stalled === String(ep.id || '')) ? f : null;
}

// ================= 1. 默认 tab = 剧本 =================
test('W344-1：单集工作区默认 tab = 剧本；hash 指定 stage 时以 hash 为准', () => {
  const src = read(PAGE);
  const seg = src.slice(src.indexOf('const [tab, setTab] = useState<TabKey>'), src.indexOf('const [ttsEnabled'));
  ok(/return globalTab \? STEPS\[0\]\.stage : 'script'/.test(seg), '单集默认剧本、全局默认大纲');
  ok(/EPISODE_TABS\.some\(t => t\.key === stage\) \? stage as TabKey/.test(seg), 'hash 的 stage 优先');
  ok(!/useState<TabKey>\(STEPS\[0\]\.stage\)/.test(src), '不再一律从大纲开始');
});

// ================= 2. 选集：W379 改版后为左栏常驻列表 =================
test('W344-2 / W379：集数列表常驻 Tab 下方左栏，右上角选集与浮层抽屉已删除', () => {
  const src = read(PAGE);
  // 右上角那一组（本季集列表按钮 / ‹ / 下拉 / ›）必须消失
  ok(!/aria-label="上一集"/.test(src) && !/aria-label="下一集"/.test(src), '上一集 / 下一集按钮已删');
  ok(!/role="listbox" aria-label="选择集"/.test(src), '顶部自定义下拉已删');
  ok(!/aria-expanded=\{seasonListOpen\}/.test(src), '「本季集列表」开合按钮已删');
  ok(!/收起集列表/.test(src), '浮层抽屉已删');
  ok(!/epMenuOpen/.test(src) && !/seasonListOpen/.test(src), '相关状态已删');
  // 左栏常驻列表（Tab 栏下方）
  ok(/data-episode-split/.test(src) && /lg:grid-cols-\[240px_minmax\(0,1fr\)\]/.test(src), '两栏：240px 列表 + 内容');
  ok(/<aside data-season-list aria-label="本季集列表"/.test(src), '常驻左栏列表');
  ok(/lg:sticky lg:top-4/.test(src), '随页面滚动保持可见');
  ok(/lg:max-h-\[calc\(100vh-2rem\)\]/.test(src), '桌面列表内部滚动');
  ok(/本季集列表/.test(src) && /\{sortedEpisodes\.length\} 集/.test(src), '表头「本季集列表 · N 集」');
  ok(/\{sortedEpisodes\.map\(e =>/.test(src), '按集号顺序列出');
  ok(/aria-current=\{active \? 'true' : undefined\}/.test(src), '当前集高亮');
  ok(/data-episode-row=\{e\.idx\}/.test(src), '行可点');
  ok(/episodeProgressMeta\(e as any\)/.test(src), '状态圆点 + 状态文案');
  ok(/w-8 shrink-0">#\{e\.idx\}<\/span>/.test(src), '行内集号');
  ok(/episodeDisplayTitle\(e\.title, e\.idx\)/.test(src), '行内标题');
  ok(/switchEpisode\(e\.id\)\.then\(\(\) => \{ setVolSeq\(undefined\); syncHash\(\{ ep: e\.idx, stage: tab \}\); \}\)/.test(src), '点选 = switchEpisode + 清卷号 + 写 hash');
  // 顺序：Tab 栏 → 左列表 → 右内容
  const iTabs = src.indexOf('EPISODE_TABS.map(t =>');
  const iSplit = src.indexOf('data-episode-split');
  const iAside = src.indexOf('data-season-list');
  const iContent = src.indexOf('data-episode-content');
  ok(iTabs > 0 && iSplit > iTabs && iAside > iSplit && iContent > iAside, 'Tab → 左列表 → 右内容');
  // 键盘切集保留
  ok(/e\.key !== 'ArrowLeft' && e\.key !== 'ArrowRight'/.test(src), '监听 ←/→');
  ok(/tagName === 'INPUT' \|\| t\.tagName === 'TEXTAREA' \|\| t\.tagName === 'SELECT'/.test(src), '输入框里不抢键');
  ok(/stepEpisode\(e\.key === 'ArrowLeft' \? -1 : 1\)/.test(src), '← 上一集 → 下一集');
  ok(/syncHash\(\{ ep: next\.idx, stage: tab \}\)/.test(src), '切集更新 hash');
});

// ================= 3. 配音开关 =================
test('W344-3：配音未启用时隐藏音色选择、显示中性「配音：未启用」，不写死成永远隐藏', () => {
  const src = read(PAGE);
  ok(/api\.settingsGet\(\)/.test(src), '从 /api/settings 读开关，不猜');
  ok(/'DRAMA_TTS_ENABLED'/.test(src), '读的键是 DRAMA_TTS_ENABLED');
  ok(/\{ttsEnabled === false \? \(/.test(src), '只有明确 false 才隐藏');
  ok(/data-tts-disabled/.test(src) && /配音：未启用/.test(src), '替代说明');
  const i = src.indexOf('data-tts-disabled');
  const seg = src.slice(i, i + 900);
  ok(/narratorUnavailable \?/.test(seg), '未关闭时仍走原音色 UI');
  ok(/读不到就保持 null/.test(src), '读不到时保持 unknown（不臆测为关）');
});

// ================= 4. 本集标题 =================
test('W344-4：标题不再用「第 N 集」占位；集号单独显示', () => {
  strictEqual(episodeDisplayTitle('雨夜黑卡，折给你看', 1), '雨夜黑卡，折给你看');
  strictEqual(episodeDisplayTitle('第 27 集', 27), '第 27 集（未命名）');
  strictEqual(episodeDisplayTitle('', 5), '第 5 集（未命名）');
  strictEqual(episodeDisplayTitle('   ', 0), '第 ? 集（未命名）');
  strictEqual(episodeDisplayTitle('第 3 集 的真相', 3), '第 3 集 的真相', '只有纯占位才替换');
  const src = read(PAGE);
  ok(/episodeDisplayTitle\(epDetail\?\.title \|\| currentEp\.title, currentEp\.idx\)/.test(src), '单集标题用真实标题');
  ok(/data-episode-title/.test(src), '标题独立元素');
  ok(/tabular-nums">第 \{currentEp\.idx\} 集</.test(src), '集号单独显示，不与标题混');
});

// ================= 5. 全季总览失败原因只给真正失败的那集 =================
test('W344-5：failure 是整季任务级字段 → 只有停点指向本集才显示失败原因', () => {
  const base = { failure: { phase: 'script', reason: '剧本自检失败' }, stalled_at_episode: 'ep27' };
  strictEqual(overviewFailure({ ...base, id: 'ep27' }).reason, '剧本自检失败');
  strictEqual(overviewFailure({ ...base, id: 'ep1' }), null);
  ok(overviewFailure({ id: 'ep1', failure: { reason: 'x' } }), '没有停点字段时不擅自丢弃');
  strictEqual(overviewFailure({ id: 'ep1' }), null);
  // W360：failed 集即使停点指向别集，也用自己的 error（总览与详情同源）
  strictEqual(
    overviewFailure({ id: 'ep7', status: 'failed', error: '第7集自检未通过', stalled_at_episode: 'ep23', failure: { reason: '第23集旧原因' } }).reason,
    '第7集自检未通过',
  );
  const lib = read(LIB);
  ok(/failed && epError/.test(lib), 'failed 集优先用集级 error');
  ok(/const ownFailure = failed && epError/.test(lib), '归属判断在 overviewRow');
});

test('W344-5：非失败集该列显示自己的状态（已生成 / 未生成 / 待重生成），没有就留空', () => {
  strictEqual(overviewProgressLabel('ready', 'ready'), '已生成');
  strictEqual(overviewProgressLabel('ready', 'composed'), '已生成');
  strictEqual(overviewProgressLabel('', ''), '');
  strictEqual(overviewProgressLabel('not_started', 'not_started'), '未生成');
  strictEqual(overviewProgressLabel('scripted', 'not_started'), '已生成');
  strictEqual(overviewProgressLabel('ready', 'not_started'), '已生成', '剧本已出也算已生成');
  strictEqual(overviewProgressLabel('paused', 'not_started'), '未生成');
  strictEqual(overviewProgressLabel('ready', 'failed'), '待重生成');
  strictEqual(overviewProgressLabel('degraded', 'partial'), '待重生成');
  strictEqual(overviewProgressLabel('running', 'assets_running'), '', '进行中不算三种状态，留空');
  const ov = read(OVERVIEW);
  // W360：失败列改为「已失败」状态 + 整行宽的人话子行，进度列仍在同一单元格
  const seg = ov.slice(ov.indexOf('r.failed ? ('), ov.indexOf('r.failed ? (') + 1000);
  ok(/r\.progressLabel \?/.test(seg), '非失败集显示自己的进度');
  ok(/失败原因 \/ 状态/.test(ov), '表头写明含义');
});

// ================= 6. 资产页网格 + 弹窗 =================
test('W344-6：资产页改成网格（缩略图 + 名称），详情在弹窗里；字段不缩水', () => {
  const src = read(PAGE);
  ok(/<AssetTile /.test(src) && /function AssetTile\(/.test(src), '网格卡片组件');
  ok(/data-asset-tile=\{asset\.id\}/.test(src), '卡片可点');
  ok(/data-asset-modal/.test(src) && /role="dialog" aria-modal="true"/.test(src), '详情弹窗');
  ok(/aria-label=\{`\$\{assetKindLabel\(modalAsset\.kind\)\}详情`\}/.test(src), '弹窗标题');
  const modalSeg = src.slice(src.indexOf('data-asset-modal'), src.indexOf('data-asset-modal') + 2600);
  ok(/<AssetCard asset=\{modalAsset\}/.test(modalSeg), '弹窗复用完整资产卡（字段一个不少）');
  ok(/onContentSaved=/.test(modalSeg) && /onSaveVoice=/.test(modalSeg) && /askAuth=\{askAuth\}/.test(modalSeg), '编辑能力都在');
  ok(/max-h-\[calc\(100vh-24px\)\] overflow-y-auto/.test(src), '弹窗内可滚动');
  ok(/onClick=\{\(\) => setAssetModalId\(null\)\}>关闭/.test(src), '关闭按钮');
  ok(/e\.key === 'Escape'\) setAssetModalId\(null\)/.test(src), 'ESC 关闭');
  strictEqual((src.match(/<AssetCard\b/g) || []).length, 1, 'AssetCard 只在弹窗里出现一次');
  ok(/noImage\?: boolean/.test(src), 'AssetCard 原有能力未删');
});

test('W344：路由短式 #/drama/:id/ep/:idx 可解析，卷号不再必需', () => {
  const lib = read(LIB);
  ok(/const mEpShort = h\.match\(\/\^\\\/drama\\\/\(\[\^\/\]\+\)\\\/ep/.test(lib), '短式路由正则');
  ok(/return `\$\{base\}\/ep\/\$\{pos\.ep\}/.test(lib), 'build 输出短式');
});
