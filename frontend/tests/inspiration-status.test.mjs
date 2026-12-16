/**
 * Lightweight TDD sanity tests for the inspiration feature (PS §4/§5/§7).
 * No jest needed: pure node. Run: `node --test tests/inspiration-status.test.mjs`
 *
 * The mapping logic mirrors frontend/src/lib/inspiration.ts (pure functions,
 * copied inline because plain node cannot import TS directly — same approach
 * as tests/api-error.test.mjs).
 *
 * Assertion groups:
 *   1. parseInspirationRoute: #/inspiration, #/inspiration/:id, #/drama/:id, non-match
 *   2. INSPIRATION_STATUS: new=cold(待评估) / adopted=ok(已采用) / rejected,superseded=muted
 *   3. blueOcean: 竞争度反向展示（100-62=38；clamp 到 0-100）
 *   4. TRIGGER_LABEL / RUN_STATUS / STAGE_LABEL 文案
 *   5. create 接口 422 响应的 missing_fields 提取
 */
import { deepStrictEqual, ok, strictEqual } from 'node:assert';
import { readdirSync, readFileSync } from 'node:fs';
import { test } from 'node:test';

// --- mirror of lib/inspiration.ts parseInspirationRoute ---
function parseInspirationRoute(hash) {
  const h = hash.replace(/^#/, '');
  if (h === '/inspiration' || h === '/inspiration/') return { name: 'inspiration-list' };
  const mInsp = h.match(/^\/inspiration\/([^/]+)$/);
  if (mInsp) return { name: 'inspiration-detail', id: decodeURIComponent(mInsp[1]) };
  return null;
}

// --- mirror of lib/inspiration.ts mappings ---
const INSPIRATION_STATUS = {
  new: { label: '待评估', tone: 'cold' },
  adopted: { label: '已采用', tone: 'ok' },
  rejected: { label: '已淘汰', tone: 'muted' },
  superseded: { label: '已替代', tone: 'muted' },
};
function blueOcean(competition) {
  const c = Number(competition);
  if (!Number.isFinite(c)) return 0;
  return Math.max(0, Math.min(100, Math.round(100 - c)));
}
const TRIGGER_LABEL = { auto: '自动', manual: '手动', auto_catchup: '补跑' };
function triggerLabel(t) { return t ? (TRIGGER_LABEL[t] ?? t) : '—'; }
const RUN_STATUS = {
  running: { label: '生成中' },
  success: { label: '已完成' },
  failed: { label: '失败' },
};
const STAGE_LABEL = {
  collect: '采集', dedupe: '去重', score: '打分', distill: '提炼',
  persist: '入库', done: '完成', failed: '失败',
};

// --- mirror of api.ts _inspirationCreate 422 branch (missing_fields 提取) ---
// 入参为返回响应 JSON 的 thunk（对应真实代码里的 await res.json()）
async function parse422(jsonThunk) {
  const j = await jsonThunk();
  let msg = '字段校验未通过';
  let missing = [];
  const d = j?.detail;
  if (typeof d === 'string') msg = d;
  else if (d && typeof d === 'object' && typeof d.message === 'string') msg = d.message;
  else if (d) msg = JSON.stringify(d);
  if (Array.isArray(j?.missing_fields)) missing = j.missing_fields.map(String);
  return { msg, missing };
}

// ============ 1. 路由解析 ============
test('路由：#/inspiration 解析为灵感库列表', () => {
  deepStrictEqual(parseInspirationRoute('#/inspiration'), { name: 'inspiration-list' });
  deepStrictEqual(parseInspirationRoute('#/inspiration/'), { name: 'inspiration-list' });
});

test('路由：#/inspiration/:id 解析为灵感详情', () => {
  deepStrictEqual(parseInspirationRoute('#/inspiration/42'), { name: 'inspiration-detail', id: '42' });
  deepStrictEqual(parseInspirationRoute('#/inspiration/abc-123'), { name: 'inspiration-detail', id: 'abc-123' });
});

test('路由：#/drama 已移交 AI 漫剧模块（本解析器返回 null）', () => {
  strictEqual(parseInspirationRoute('#/drama/dp_x9'), null);
  strictEqual(parseInspirationRoute('#/drama'), null);
});

test('路由：非灵感 hash 返回 null，不影响既有路由', () => {
  strictEqual(parseInspirationRoute('#/novel'), null);
  strictEqual(parseInspirationRoute('#/novel/job_1'), null);
  strictEqual(parseInspirationRoute('#/audiobooks'), null);
  strictEqual(parseInspirationRoute('#/daily/2026-12-06'), null);
  strictEqual(parseInspirationRoute(''), null);
});

// ============ 2. 灵感状态映射（§5.1） ============
test('状态映射：new=cold(待评估)、adopted=ok(已采用)', () => {
  strictEqual(INSPIRATION_STATUS.new.label, '待评估');
  strictEqual(INSPIRATION_STATUS.new.tone, 'cold');
  strictEqual(INSPIRATION_STATUS.adopted.label, '已采用');
  strictEqual(INSPIRATION_STATUS.adopted.tone, 'ok');
});

test('状态映射：rejected / superseded 均为 muted 文案区分', () => {
  strictEqual(INSPIRATION_STATUS.rejected.label, '已淘汰');
  strictEqual(INSPIRATION_STATUS.rejected.tone, 'muted');
  strictEqual(INSPIRATION_STATUS.superseded.label, '已替代');
  strictEqual(INSPIRATION_STATUS.superseded.tone, 'muted');
  ok(INSPIRATION_STATUS.rejected.label !== INSPIRATION_STATUS.superseded.label, '淘汰与替代文案不能混用');
});

// ============ 3. 蓝海度（§5.2：竞争度反向展示） ============
test('蓝海度 = 100 - 竞争度', () => {
  strictEqual(blueOcean(62), 38);
  strictEqual(blueOcean(0), 100);
  strictEqual(blueOcean(100), 0);
});

test('蓝海度：越界 clamp 且非法输入归零', () => {
  strictEqual(blueOcean(120), 0);
  strictEqual(blueOcean(-10), 100);
  strictEqual(blueOcean(undefined), 0);
  strictEqual(blueOcean('not-a-number'), 0);
});

// ============ 4. 运行文案 ============
test('触发方式文案：auto/manual/auto_catchup', () => {
  strictEqual(triggerLabel('auto'), '自动');
  strictEqual(triggerLabel('manual'), '手动');
  strictEqual(triggerLabel('auto_catchup'), '补跑');
  strictEqual(triggerLabel(null), '—');
});

test('运行状态与阶段文案', () => {
  strictEqual(RUN_STATUS.running.label, '生成中');
  strictEqual(RUN_STATUS.success.label, '已完成');
  strictEqual(RUN_STATUS.failed.label, '失败');
  strictEqual(STAGE_LABEL.collect, '采集');
  strictEqual(STAGE_LABEL.dedupe, '去重');
  strictEqual(STAGE_LABEL.score, '打分');
  strictEqual(STAGE_LABEL.distill, '提炼');
  strictEqual(STAGE_LABEL.persist, '入库');
});

// ============ 5. 一键创建 422 → missing_fields（§7.8） ============
test('422 响应：string detail + missing_fields 数组', async () => {
  const r = await parse422(async () => ({
    detail: '主题不足 200 字，无法直接创建',
    missing_fields: ['theme'],
  }));
  strictEqual(r.msg, '主题不足 200 字，无法直接创建');
  deepStrictEqual(r.missing, ['theme']);
});

test('422 响应：object detail 与多字段 missing_fields', async () => {
  const r = await parse422(async () => ({
    detail: { message: 'audience 非法、题材不在库中' },
    missing_fields: ['audience', 'genre'],
  }));
  strictEqual(r.msg, 'audience 非法、题材不在库中');
  deepStrictEqual(r.missing, ['audience', 'genre']);
});

test('422 响应：缺 missing_fields 时降级为空数组', async () => {
  const r = await parse422(async () => ({ detail: '校验失败' }));
  strictEqual(r.msg, '校验失败');
  deepStrictEqual(r.missing, []);
});

// ============ 6. W278 顶栏灵感计数（stats 接口 + 降级 + 失败态） ============
// --- mirror of lib/inspiration.ts ---
const COUNTS_FALLBACK_PAGE_SIZE = 100;
const COUNTS_FALLBACK_WARN = 'stats 接口未就绪，计数退化为前 100 条';
const COUNTS_FAILED_TITLE = '灵感计数加载失败，可刷新页面重试';
const COUNTS_TTL_MS = 30_000;
function isStatsUnavailable(status, body) {
  const n = Number(status);
  if (n === 404 || n === 405) return true;
  if (n === 422 && Array.isArray(body?.detail)) {
    return body.detail.some(d => Array.isArray(d?.loc) && d.loc[0] === 'path' && d.loc[1] === 'item_id');
  }
  return false;
}
function countNum(v) { const n = Number(v); return Number.isFinite(n) ? n : 0; }
function countsFromStats(s) {
  return {
    total: countNum(s?.total), fresh: countNum(s?.pending), adopted: countNum(s?.adopted),
    duplicates: countNum(s?.duplicate_count), source: 'stats',
  };
}
function countsFromList(d) {
  const items = Array.isArray(d?.items) ? d.items : [];
  return {
    total: d?.total == null ? items.length : countNum(d.total),
    fresh: items.filter(it => it?.status === 'new').length,
    adopted: items.filter(it => it?.status === 'adopted').length,
    duplicates: null, source: 'list',
  };
}
function countsCapsules(counts, failed, opts = {}) {
  const labels = opts.labels ?? ['灵感', '待评估', '已采用'];
  const failedTitle = opts.failedTitle ?? COUNTS_FAILED_TITLE;
  if (failed) {
    return {
      chips: [
        { label: labels[0], value: '—', tone: 'brand' },
        { label: labels[1], value: '—', tone: 'cold' },
        { label: labels[2], value: '—', tone: 'ok' },
      ],
      title: failedTitle,
    };
  }
  if (!counts) return { chips: [{ label: labels[0], value: '00', tone: 'brand' }], title: opts.loadingTitle ?? '灵感计数加载中' };
  const pad = n => String(n).padStart(2, '0');
  const tail = opts.tail ?? (counts.source === 'stats'
    ? ` · 被合并的重复项 ${counts.duplicates ?? 0}`
    : ` · 降级：按前 ${COUNTS_FALLBACK_PAGE_SIZE} 条统计`);
  return {
    chips: [
      { label: labels[0], value: pad(counts.total), tone: 'brand' },
      ...(counts.total > 0 ? [
        { label: labels[1], value: pad(counts.fresh), tone: 'cold' },
        { label: labels[2], value: pad(counts.adopted), tone: 'ok' },
      ] : []),
    ],
    title: `${labels[0]} ${counts.total} · ${labels[1]} ${counts.fresh} · ${labels[2]} ${counts.adopted}${tail}`,
  };
}

test('W278：stats 成功 → 三个计数与胶囊', () => {
  const c = countsFromStats({ total: 11, pending: 11, adopted: 0, duplicate_count: 5 });
  deepStrictEqual(c, { total: 11, fresh: 11, adopted: 0, duplicates: 5, source: 'stats' });
  const cap = countsCapsules(c, false);
  deepStrictEqual(cap.chips.map(x => [x.label, x.value]), [['灵感', '11'], ['待评估', '11'], ['已采用', '00']]);
  ok(cap.title.includes('被合并的重复项 5'), cap.title);
  // 字段缺失 / 非法 → 0，不出 NaN
  strictEqual(countsFromStats({}).total, 0);
  strictEqual(countsFromStats(null).adopted, 0);
  // 源码层：顶栏必须走 stats 接口
  const page = readFileSync(new URL('../src/app/page.tsx', import.meta.url), 'utf8');
  ok(/api\.inspirationStats\(\)/.test(page), 'loadInspCounts 必须调用 stats 接口');
});

test('W278：stats 404/405 → 降级列表前 100 条并 warn；其它状态不降级', () => {
  strictEqual(isStatsUnavailable(404), true);
  strictEqual(isStatsUnavailable(405), true);
  strictEqual(isStatsUnavailable('404'), true);
  strictEqual(isStatsUnavailable(500), false);
  strictEqual(isStatsUnavailable(422), false);
  strictEqual(isStatsUnavailable(undefined), false);
  // 生产实测：stats 路由没注册时路径落到 /{item_id}(int) → 422 path/item_id 解析失败，也算未就绪
  strictEqual(isStatsUnavailable(422, {
    detail: [{ type: 'int_parsing', loc: ['path', 'item_id'], msg: 'Input should be a valid integer', input: 'stats' }],
  }), true);
  // stats 自己的校验错误（不是路径解析失败）不算未就绪 → 走失败态
  strictEqual(isStatsUnavailable(422, { detail: [{ loc: ['query', 'page_size'], msg: 'x' }] }), false);
  strictEqual(isStatsUnavailable(422, { detail: '校验失败' }), false);
  strictEqual(COUNTS_FALLBACK_PAGE_SIZE, 100, '后端上限 100，绝不能再发 500');
  ok(COUNTS_FALLBACK_WARN.includes('stats 接口未就绪') && COUNTS_FALLBACK_WARN.includes('前 100 条'), COUNTS_FALLBACK_WARN);
  const items = Array.from({ length: 11 }, (_, i) => ({ id: i + 1, status: i < 9 ? 'new' : 'adopted' }));
  const c = countsFromList({ items, total: 11 });
  deepStrictEqual(c, { total: 11, fresh: 9, adopted: 2, duplicates: null, source: 'list' });
  ok(countsCapsules(c, false).title.includes('降级'));
  // 源码层：降级分支 + warn + 页大小常量；灵感计数这段里不得再出现 page_size: 500
  const page = readFileSync(new URL('../src/app/page.tsx', import.meta.url), 'utf8');
  const start = page.indexOf('const loadInspCounts');
  const end = page.indexOf('useEffect', start);
  const block = page.slice(start, end);
  ok(start > 0 && end > start, '找不到 loadInspCounts 区块');
  ok(/isStatsUnavailable\(\(e as any\)\?\.status, \(e as any\)\?\.body\)/.test(block), '必须把错误体一起传给 isStatsUnavailable');
  ok(/console\.warn\(COUNTS_FALLBACK_WARN\)/.test(block), '404/405 必须降级并 warn');
  ok(/page_size: COUNTS_FALLBACK_PAGE_SIZE/.test(block), '降级页大小必须用常量');
  ok(!/page_size: 500/.test(block), '灵感计数不得再发 page_size=500');
});

test('W278：计数失败 → 三个胶囊显示「—」并带 title（不静默、不消失）', () => {
  const cap = countsCapsules(null, true);
  deepStrictEqual(cap.chips.map(x => x.value), ['—', '—', '—']);
  deepStrictEqual(cap.chips.map(x => x.label), ['灵感', '待评估', '已采用']);
  strictEqual(cap.title, COUNTS_FAILED_TITLE);
  ok(cap.title.length > 0, '失败必须有 title 提示');
  // 加载中（还没拿到、也没失败）保持原样
  deepStrictEqual(countsCapsules(null, false).chips.map(x => x.value), ['00']);
  // 源码层：失败态要传到胶囊，胶囊组要挂 title
  const page = readFileSync(new URL('../src/app/page.tsx', import.meta.url), 'utf8');
  ok(/countsCapsules\(inspCounts, inspCountsFailed\)/.test(page), '胶囊必须接收失败态');
  ok(/title=\{statusTitle\}/.test(page), '胶囊组必须挂 title');
});

test('W278：列表页加载完成不再广播「数据变了」（否则每次导航都重打一遍计数）', () => {
  const src = readFileSync(new URL('../src/components/InspirationPage.tsx', import.meta.url), 'utf8');
  const start = src.indexOf('const load = useCallback');
  const end = src.indexOf('useEffect', start);
  const block = src.slice(start, end);
  ok(start > 0 && end > start, '找不到列表页 load 区块');
  ok(!/notifyInspirationRefreshed\(\)/.test(block), '列表加载完成不等于数据变了，不得广播');
  // 真实变更的广播必须还在：一次生成刚结束
  ok(/prevRunning\.current && !d\.running/.test(src) && /notifyInspirationRefreshed\(\)/.test(src), '生成结束的广播要保留');
  // 顶栏：事件强制刷新 + 在途去重 + TTL 节流
  const page = readFileSync(new URL('../src/app/page.tsx', import.meta.url), 'utf8');
  const s2 = page.indexOf('const loadInspCounts');
  const block2 = page.slice(s2, page.indexOf('useEffect', s2));
  ok(/if \(st\.inflight\)/.test(block2) && /st\.queued = true/.test(block2), '在途必须去重并排队');
  ok(/Date\.now\(\) - st\.at < COUNTS_TTL_MS/.test(block2), 'TTL 内不得重复打接口');
  ok(/loadInspCounts\(true\)/.test(block2), '事件必须能强制刷新');
});

// ============ 7. W279 漫剧顶栏计数（page_size 改上限 + 失败显示「—」） ============
const DRAMA_OPTS = {
  labels: ['作品', '进行中', '已合成'],
  failedTitle: '漫剧计数加载失败，可刷新页面重试',
  loadingTitle: '漫剧计数加载中',
  tail: ' · 按前 100 条统计',
};

test('W279：漫剧计数胶囊——成功 / 失败显示「—」+ title', () => {
  const good = countsCapsules({ total: 6, fresh: 2, adopted: 3, duplicates: null, source: 'list' }, false, DRAMA_OPTS);
  deepStrictEqual(good.chips.map(x => [x.label, x.value]), [['作品', '06'], ['进行中', '02'], ['已合成', '03']]);
  ok(good.title.includes('按前 100 条统计') && !good.title.includes('降级'), good.title);
  const bad = countsCapsules(null, true, DRAMA_OPTS);
  deepStrictEqual(bad.chips.map(x => x.value), ['—', '—', '—']);
  deepStrictEqual(bad.chips.map(x => x.label), ['作品', '进行中', '已合成']);
  strictEqual(bad.title, '漫剧计数加载失败，可刷新页面重试');
  // 灵感那组不受影响
  strictEqual(countsCapsules(null, true).title, COUNTS_FAILED_TITLE);
  strictEqual(countsCapsules(null, true).chips[0].label, '灵感');
});

test('W279：全仓不再有 page_size > 100 的调用；漫剧计数留了说明注释', () => {
  const files = [];
  const walk = (dirUrl) => {
    for (const ent of readdirSync(dirUrl, { withFileTypes: true })) {
      if (ent.isDirectory()) walk(new URL(ent.name + '/', dirUrl));
      else if (/\.(ts|tsx)$/.test(ent.name)) files.push(new URL(ent.name, dirUrl));
    }
  };
  walk(new URL('../src/', import.meta.url));
  ok(files.length > 20, `扫描到 ${files.length} 个源文件`);
  const over = [];
  for (const f of files) {
    const src = readFileSync(f, 'utf8');
    for (const m of src.matchAll(/page_size\s*[:=]\s*(\d+)/g)) {
      if (Number(m[1]) > 100) over.push(`${f.pathname.split('/src/')[1]}:${m[1]}`);
    }
  }
  deepStrictEqual(over, [], `page_size 超过后端上限 100 的调用：${over.join(', ')}`);
  const page = readFileSync(new URL('../src/app/page.tsx', import.meta.url), 'utf8');
  ok(page.includes('// 后端列表上限 100；漫剧项目增速慢，远期若要准确总数需改后端 stats 接口'), '必须留说明注释');
  ok(/api\.dramaList\(\{ page: 1, page_size: 100 \}\)/.test(page), '漫剧计数必须用 page_size: 100');
  ok(/setDramaCountsFailed\(true\)/.test(page), '漫剧计数失败必须进入失败态');
});
