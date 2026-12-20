/**
 * W386 灵感「来源管理」：地址显示实际检索地址、类型标出搜索通道、api 弹窗提示。
 * 纯 node：`node --test tests/inspiration-sources-w386.test.mjs`
 *
 * 后端契约（W385）：GET /api/inspirations/sources 每条加
 *   effective_url: string（api 源 = 实际检索地址；searxng 时 http://127.0.0.1:8080/search；html/rss = url）
 *   search_provider: string（api 源 = "searxng" | "magpie"；其它 ""）
 * 原有 url 等字段保留；字段缺失时前端回退，不崩。
 */
import { ok, strictEqual } from 'node:assert';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

const PAGE = new URL('../src/components/InspirationPage.tsx', import.meta.url);
const LIB = new URL('../src/lib/inspiration.ts', import.meta.url);
const read = u => readFileSync(u, 'utf8');

// ---------------- 镜像：lib/inspiration.ts 的 W386 助手 ----------------
function searchProviderLabel(provider) {
  const v = String(provider ?? '').trim();
  if (!v) return '';
  const low = v.toLowerCase();
  if (low === 'searxng') return 'SearXNG';
  if (low === 'magpie') return 'magpie';
  return v;
}
function sourceEffectiveUrl(s) {
  const eff = typeof s?.effective_url === 'string' ? s.effective_url.trim() : '';
  if (eff) return eff;
  return typeof s?.url === 'string' ? s.url.trim() : '';
}
function sourceEffectiveHint(effectiveUrl, provider) {
  const url = String(effectiveUrl ?? '').trim();
  const prov = searchProviderLabel(provider);
  const head = '实际检索地址由系统搜索通道决定';
  const tail = '；此地址仅作记录';
  if (url && prov) return `${head}：${url}（当前 ${prov}）${tail}`;
  if (url) return `${head}：${url}${tail}`;
  if (prov) return `${head}（当前 ${prov}）${tail}`;
  return `${head}${tail}`;
}
function sourceTypeLabel(t, provider) {
  if (t === 'rss') return 'RSS';
  if (t === 'html') return 'HTML 榜单';
  if (t === 'api') {
    const prov = searchProviderLabel(provider);
    return prov ? `搜索 API · ${prov}` : '搜索 API';
  }
  return t || '—';
}

// 真实数据（生产来源表：两条 api 源；DB url 是旧的 magpie 地址）
const API_SRC = {
  id: 1, name: '联网搜索（SearXNG）', source_type: 'api',
  url: 'https://magpie.ls-lh.cn/v1/responses',
  effective_url: 'http://127.0.0.1:8080/search', search_provider: 'searxng',
};
const MAGPIE_SRC = {
  id: 2, name: '联网搜索（Magpie）', source_type: 'api',
  url: 'https://magpie.ls-lh.cn/v1/responses',
  effective_url: 'http://127.0.0.1:8080/search', search_provider: 'magpie',
};
const RSS_SRC = { id: 3, name: '起点月票榜', source_type: 'rss', url: 'https://example.com/rss', effective_url: 'https://example.com/rss', search_provider: '' };

test('W386-1：地址列显示 effective_url（不是旧的 magpie url）；title 同源', () => {
  strictEqual(sourceEffectiveUrl(API_SRC), 'http://127.0.0.1:8080/search');
  strictEqual(sourceEffectiveUrl(RSS_SRC), 'https://example.com/rss');
  const src = read(PAGE);
  ok(/title=\{sourceEffectiveUrl\(s\)\}>\{sourceEffectiveUrl\(s\) \|\| '—'\}/.test(src), '单元格与 title 都用实际地址');
  ok(!/title=\{String\(s\.url \|\| ''\)\}/.test(src), '不再用 s.url 做 title');
});

test('W386-1：后端未部署（无 effective_url / search_provider）回退 s.url + 「搜索 API」，不崩', () => {
  const old = { id: 1, name: '联网搜索', source_type: 'api', url: 'https://magpie.ls-lh.cn/v1/responses' };
  strictEqual(sourceEffectiveUrl(old), 'https://magpie.ls-lh.cn/v1/responses');
  strictEqual(sourceTypeLabel(old.source_type, old.search_provider), '搜索 API');
  strictEqual(sourceEffectiveUrl(null), '');
  strictEqual(sourceEffectiveUrl({ effective_url: 123, url: 'https://x.test/a' }), 'https://x.test/a', '非字符串忽略');
  strictEqual(sourceEffectiveUrl({}), '');
  // 组件源码里的兜底
  const src = read(PAGE);
  ok(/sourceEffectiveUrl\(s\) \|\| '—'/.test(src), '空地址显示 —');
});

test('W386-2：类型列 api 源带搜索通道（searxng → SearXNG；magpie → magpie；缺失退回）', () => {
  strictEqual(sourceTypeLabel('api', 'searxng'), '搜索 API · SearXNG');
  strictEqual(sourceTypeLabel('api', 'magpie'), '搜索 API · magpie');
  strictEqual(sourceTypeLabel('api', ''), '搜索 API');
  strictEqual(sourceTypeLabel('api', null), '搜索 API');
  strictEqual(sourceTypeLabel('api', undefined), '搜索 API');
  strictEqual(sourceTypeLabel('api', 'SEARXNG'), '搜索 API · SearXNG', '大小写容错');
  strictEqual(sourceTypeLabel('rss', 'searxng'), 'RSS', 'rss 不加通道');
  strictEqual(sourceTypeLabel('html', 'searxng'), 'HTML 榜单');
  const src = read(PAGE);
  ok(/sourceTypeLabel\(s\.source_type, s\.search_provider\)/.test(src), '表格传 search_provider');
  ok(/sourceTypeLabel\(t\)/.test(src), '弹窗类型按钮不传 provider（保持「搜索 API」）');
});

test('W386-3：api 弹窗的提示文案（地址 + 当前通道 + 仅作记录）', () => {
  strictEqual(
    sourceEffectiveHint('http://127.0.0.1:8080/search', 'searxng'),
    '实际检索地址由系统搜索通道决定：http://127.0.0.1:8080/search（当前 SearXNG）；此地址仅作记录',
  );
  strictEqual(
    sourceEffectiveHint('http://127.0.0.1:8080/search', 'magpie'),
    '实际检索地址由系统搜索通道决定：http://127.0.0.1:8080/search（当前 magpie）；此地址仅作记录',
  );
  strictEqual(sourceEffectiveHint('http://x/search', ''), '实际检索地址由系统搜索通道决定：http://x/search；此地址仅作记录');
  strictEqual(sourceEffectiveHint('', 'searxng'), '实际检索地址由系统搜索通道决定（当前 SearXNG）；此地址仅作记录');
  strictEqual(sourceEffectiveHint('', ''), '实际检索地址由系统搜索通道决定；此地址仅作记录');
  strictEqual(sourceEffectiveHint(null, null), '实际检索地址由系统搜索通道决定；此地址仅作记录');
});

test('W386-3：弹窗只在 sourceType=api 时显示提示；编辑用本条，新增用列表当前通道', () => {
  const src = read(PAGE);
  ok(/data-source-effective-hint/.test(src), '提示节点');
  ok(/\{sourceType === 'api' && \(/.test(src), '仅 api 类型渲染');
  const seg = src.slice(src.indexOf('data-source-effective-hint') - 500, src.indexOf('data-source-effective-hint') + 600);
  ok(/sourceEffectiveHint\(/.test(seg), '复用纯函数');
  ok(/source\?\.source_type === 'api' \? source\?\.effective_url/.test(src), '编辑 api 源用本条 effective_url');
  ok(/apiHint\?\.effective_url/.test(src), '新增/切换类型用列表当前通道');
  ok(/onApiHint=\{setApiSourceHint\}/.test(src), '列表把当前通道交给弹窗');
  ok(/apiHint=\{apiSourceHint\}/.test(src), '弹窗接收 apiHint');
  ok(/const api = items\.find\(s => s\.source_type === 'api'\)/.test(src), '从列表现有 api 源取通道');
  ok(/effective_url: String\(api\?\.effective_url \|\| ''\)/.test(src), '取 effective_url');
  ok(/provider: String\(api\?\.search_provider \|\| ''\)/.test(src), '取 search_provider');
});

test('W386-4：其余列/字段未动（启用 / 最近抓取 / 状态）', () => {
  const src = read(PAGE);
  ok(/s\.last_fetch_at \? relativeTime\(s\.last_fetch_at\) : '—'/.test(src), '最近抓取');
  ok(/okStatus \? '正常' : '异常'/.test(src), '状态');
  ok(/\{enabled \? '启用' : '停用'\}/.test(src), '启用');
  ok(/inspirationSources\(\)/.test(src), '仍然读同一个接口');
  // 后端字段名：effective_url / search_provider
  const lib = read(LIB);
  ok(/s\?\.effective_url/.test(lib) && /search_provider/.test(src), '字段名与契约一致');
});
