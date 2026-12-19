/**
 * W379 单集制作页改版：集数列表常驻左栏 + 内容右栏（去掉右上角选集）。
 * 纯 node：`node --test tests/drama-ux-w379.test.mjs`
 */
import { ok, strictEqual } from 'node:assert';
import { existsSync, readFileSync } from 'node:fs';
import { test } from 'node:test';

const PAGE = new URL('../src/components/DramaWorkbenchPage.tsx', import.meta.url);
const CSS = new URL('../src/app/globals.css', import.meta.url);
const DEAD = new URL('../src/components/DramaEpisodeDrawer.tsx', import.meta.url);
const read = u => readFileSync(u, 'utf8');

// ---------------- 镜像：点行行为（当前集不动，其它集切集并写 hash） ----------------
function rowClick(active, idx) {
  if (active) return { switch: false, hash: null };
  return { switch: true, hash: `#/drama/p/ep/${idx}/script` };
}

test('W379-1：左栏列表行——当前集高亮且点击不重复切集，其它集切换并写短式 hash', () => {
  strictEqual(rowClick(true, 3).switch, false);
  strictEqual(rowClick(false, 5).switch, true);
  strictEqual(rowClick(false, 5).hash, '#/drama/p/ep/5/script');

  const src = read(PAGE);
  ok(/aria-current=\{active \? 'true' : undefined\}/.test(src), '当前集 aria-current');
  ok(/background: active \? 'rgba\(var\(--brand-600\),0\.14\)' : undefined/.test(src), '当前集高亮底');
  ok(/if \(!active\) \{ void switchEpisode\(e\.id\)\.then/.test(src), '当前集点击不重复切集');
  ok(/setVolSeq\(undefined\); syncHash\(\{ ep: e\.idx, stage: tab \}\)/.test(src), '切集清卷号 + 写短式 hash');
});

test('W379-2：右上角选集确实消失（按钮 / 下拉 / ‹› / 浮层抽屉都没了）', () => {
  const src = read(PAGE);
  ok(!/aria-label="选择集"/.test(src), '选集下拉/弹层已删');
  ok(!/aria-haspopup="listbox"/.test(src), '无自定义下拉');
  ok(!/aria-label="上一集"|aria-label="下一集"/.test(src), '‹ › 按钮已删');
  ok(!/本季集列表<\/button>|收起集列表/.test(src), '右上角「本季集列表」按钮/收起文案已删');
  ok(!/id="season-ep-list"/.test(src), '浮层抽屉已删');
  ok(!/seasonListOpen|epMenuOpen/.test(src), '相关 state 已删');
  // 原有保留项
  ok(/StepBar episode=\{epDetail\}/.test(src), 'StepBar 保留');
  ok(/tabular-nums">第 \{currentEp\.idx\} 集</.test(src), '「第 N 集 标题 状态」行保留');
  ok(/onClick=\{addEpisode\}>＋ 加一集</.test(src), '「＋ 加一集」保留');
  ok(/WORKSPACES\.map\(w =>/.test(src), '工作区切换保留');
});

test('W379-3：桌面为 Tab 下方两栏（240 列表 + 内容），窄屏列表折叠到内容上方限高滚动', () => {
  const src = read(PAGE);
  const iSplit = src.indexOf('data-episode-split');
  const split = src.slice(src.lastIndexOf('<div', iSplit), src.indexOf('data-episode-content') + 200);
  ok(split.includes('grid-cols-1 lg:grid-cols-[240px_minmax(0,1fr)]'), '桌面两栏 / 窄屏单栏');
  ok(/max-h-\[240px\] lg:max-h-\[calc\(100vh-2rem\)\]/.test(split), '窄屏限高 240，桌面占满视口可内部滚动');
  ok(/flex-1 min-h-0 overflow-y-auto/.test(split), '列表自身内部滚动（30 集不拉长页面）');
  ok(/lg:sticky lg:top-4/.test(split), '桌面 sticky 常驻');
  // DOM 顺序：aside 在内容之前 → 窄屏自然折叠到内容上方
  ok(split.indexOf('<aside') < split.indexOf('data-episode-content'), '列表在内容之前');
  // 列表行样式沿用：状态点 / #集号 / 标题 / 状态文案
  ok(/badge-dot shrink-0/.test(split) && /episodeProgressMeta\(e as any\)/.test(split), '状态圆点');
  ok(/#\{e\.idx\}/.test(split), '集号');
  ok(/episodeDisplayTitle\(e\.title, e\.idx\)/.test(split), '标题');
  ok(/>\{m\.label\}</.test(split), '状态文案');
  ok(/title=\{episodeDisplayTitle\(e\.title, e\.idx\)\}/.test(split), '截断标题有 tooltip');
});

test('W379-4：全局工作区保持原样（2/3 + 1/3，无集列表）', () => {
  const src = read(PAGE);
  ok(/grid grid-cols-1 lg:grid-cols-3 gap-5 items-start/.test(src), '外层仍是 2/3 + 1/3');
  const iGlobal = src.indexOf("workspace === 'global' ? (");
  const iSplit = src.indexOf('data-episode-split');
  ok(iGlobal > 0 && iSplit > iGlobal, '全局分支在单集分栏之前');
  const seg = src.slice(iGlobal, iSplit);
  ok(/tabOutline/.test(seg) && /DramaVolumesPanel/.test(seg) && /DramaSeasonOverview/.test(seg), '全局各 Tab 原样');
  ok(!/data-season-list/.test(seg), '全局工作区不渲染集列表');
});

test('W379-5：窄内容列按容器宽度适配——台词表不再被裁、画廊不再挤成竖排按钮', () => {
  const src = read(PAGE);
  const css = read(CSS);
  // 内容列是 CSS 容器
  ok(/className="min-w-0 ep-split-content" data-episode-content/.test(src), '内容列容器');
  ok(/\.ep-split-content \{ container-type: inline-size; \}/.test(css), 'globals.css 定义 container-type');
  // 台词表：表内列用容器查询隐藏，保住台词条数；overflow-x-auto 兜底
  const i = src.indexOf('data-script-shots-table');
  const seg = src.slice(src.lastIndexOf('<div', i), i + 1200);
  ok(/overflow-x-auto/.test(seg), 'overflow-x-auto 兜底');
  ok(/ep-script-table/.test(seg) && /min-w-\[440px\]/.test(seg), '表格类 + 最小宽度降到 440');
  ok(/ep-col-lang/.test(src) && /ep-col-scene/.test(src), '镜头语言/场号列走容器类');
  ok(/@container \(min-width: 512px\)/.test(css) && /@container \(min-width: 768px\)/.test(css), '容器 ≥512 出场号、≥768 出镜头语言');
  // 画廊：容器查询列数（497 → 3 列），不按视口 xl 硬排 5 列
  ok(/className="ep-gallery"/.test(src), '画廊用 .ep-gallery');
  ok(/\.ep-gallery \{[^}]*grid-template-columns: repeat\(2/.test(css), '默认 2 列');
  ok(/@container \(min-width: 448px\) \{\s*\.ep-gallery \{ grid-template-columns: repeat\(3/.test(css), '容器 ≥448 → 3 列');
  ok(/@container \(min-width: 1024px\) \{\s*\.ep-gallery \{ grid-template-columns: repeat\(5/.test(css), '宽容器 → 5 列');
  ok(!/ lg:grid-cols-4 xl:grid-cols-5 gap-2\.5/.test(src), '不再按视口硬排 5 列');
  // 卡片按钮行可换行，不把「重生成此镜」挤成竖排
  const gi = src.indexOf('className="ep-gallery"');
  ok(/flex items-center gap-1 flex-wrap/.test(src.slice(gi, gi + 3000)), '卡片按钮行 flex-wrap');
});

test('W379-6：死代码 DramaEpisodeDrawer 已删除，不留第二套选集实现', () => {
  ok(!existsSync(DEAD), 'DramaEpisodeDrawer.tsx 不存在');
  const src = read(PAGE);
  ok(!/DramaEpisodeDrawer|EpisodeDrawer/.test(src), '页面不再引用它');
});
