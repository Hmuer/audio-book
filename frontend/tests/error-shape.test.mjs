/**
 * W326 错误码化 · 纯逻辑回归。
 * 纯 node：`node --test tests/error-shape.test.mjs`
 * 逻辑与 src/lib/api.ts / src/lib/drama.ts 同源（镜像 + 源码层断言）。
 *
 * 三条口径：
 * 1) 错误体按 detail.detail → detail.message → 顶层 message → 兜底文案，绝不把裸 JSON 甩给用户；
 * 2) 401 在 _fetch 抛出时就带 status=401，调用方按状态判断；
 * 3) 阶段 422 先看 code（STAGE_PREREQUISITE_MISSING），中文文案只做兜底。
 */
import { deepStrictEqual, ok, strictEqual } from 'node:assert';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

const API = new URL('../src/lib/api.ts', import.meta.url);
const DRAMA = new URL('../src/lib/drama.ts', import.meta.url);
const PAGE = new URL('../src/components/DramaWorkbenchPage.tsx', import.meta.url);
const USER = new URL('../src/components/UserMenu.tsx', import.meta.url);
const LOGIN = new URL('../src/components/LoginPage.tsx', import.meta.url);
const STATUS_TEST = new URL('./drama-status.test.mjs', import.meta.url);
const read = u => readFileSync(u, 'utf8');

// ---------------- 镜像：对象型 detail 的可读文案 ----------------
function objectDetailText(d, topMessage) {
  if (!d || typeof d !== 'object' || Array.isArray(d)) return null;
  const readable = [d.detail, d.message, topMessage]
    .find(x => typeof x === 'string' && x.trim());
  return typeof readable === 'string' ? readable : '请求失败（后端未给出可读原因）';
}

// ---------------- 镜像：dramaErrInfo ----------------
function dramaErrInfo(e) {
  const err = e;
  const status = Number(err?.status) || 0;
  const raw = String(err?.detail || err?.message || e || '未知错误');
  return { status, detail: raw.replace(/^HTTP \d+:\s*/, ''), code: String(err?.code || '') };
}

// ================= 1. 三种错误体形状 =================
test('R20：{detail:{code,detail}} → 取内层可读文案，不甩裸 JSON', () => {
  const d = { code: 'STAGE_PREREQUISITE_MISSING', detail: '请先生成大纲与设定' };
  strictEqual(objectDetailText(d), '请先生成大纲与设定');
  const src = read(API);
  ok(/\[d\.detail, d\.message, body\?\.message\]/.test(src), '取值顺序：detail.detail → detail.message → 顶层 message');
  ok(/function readableErrorText\(body: any\): string/.test(src), '四个 fetcher 共用同一个取文案函数');
  ok(/请求失败（后端未给出可读原因）/.test(src), '没有可读文案时给中文兜底');
});

test('R20：{detail:{message}} 与 {detail:{code}} 都能给可读结果', () => {
  strictEqual(objectDetailText({ message: '预算不足' }), '预算不足');
  // 只有 code 没有文案 → 兜底，而不是 JSON.stringify(d)
  const onlyCode = objectDetailText({ code: 'SOME_CODE' });
  strictEqual(onlyCode, '请求失败（后端未给出可读原因）');
  ok(!/JSON\.stringify\(d\)/.test(read(API)), 'api.ts 不再把对象 detail 直接序列化给用户');
});

test('R20：字符串型 detail 与数组型 detail 不受影响', () => {
  const src = read(API);
  ok(/typeof d === 'string'/.test(src), '字符串 detail 走原文');
  ok(/Array\.isArray\(d\)/.test(src), '校验错误数组仍逐字段翻中文');
  // dramaErrInfo 仍原样带出 detail
  deepStrictEqual(dramaErrInfo({ status: 409, detail: '已有任务在运行' }),
    { status: 409, detail: '已有任务在运行', code: '' });
  // dramaErrInfo 会剥掉「HTTP 500: 」前缀，只留后端给的原因
  deepStrictEqual(dramaErrInfo({ status: 0, message: 'HTTP 500: 炸了' }),
    { status: 0, detail: '炸了', code: '' });
});

// ================= 2. 401 → status =================
test('R20：_fetch 的 401 抛出对象带 status=401', () => {
  const src = read(API);
  const seg = src.slice(src.indexOf('if (res.status === 401)'), src.indexOf('if (!res.ok)'));
  ok(/authErr\.status = 401/.test(seg), '401 错误对象带 status');
  ok(/clearToken\(\)/.test(seg), '仍然清 token');
  ok(/_onAuthFail/.test(seg), '仍然触发登录跳转');
});

test('R20：UserMenu 按 status===401 判断，文案兜底保留', () => {
  const src = read(USER);
  ok(/e\?\.status === 401/.test(src), '先按 status 判断 401');
  ok(/msg\.includes\('401'\)/.test(src), '文案兜底还在（旧后端/其它路径）');
  ok(/e\?\.status === 400/.test(src), '原密码错误也按 status 400 判断');
  // 判断顺序：status 分支要在文案分支之前
  ok(src.indexOf('e?.status === 400') < src.indexOf("msg.includes('400') && msg.includes('原密码')"),
    'status 分支在前');
});

// ================= 3. 阶段 422 → code 优先 =================
test('R20：阶段 422 先按 STAGE_PREREQUISITE_MISSING，文案匹配退为兜底', () => {
  const src = read(PAGE);
  const iCode = src.indexOf("info.code === 'STAGE_PREREQUISITE_MISSING'");
  const iText = src.indexOf("info.detail.includes('大纲')");
  ok(iCode > 0 && iText > iCode, 'code 判断必须写在文案判断之前');
  const seg = src.slice(src.indexOf('} else if (info.status === 422) {'), iText + 60);
  ok(/if \(info\.code === 'STAGE_PREREQUISITE_MISSING'\) \{\s*setTab\('outline'\);/.test(seg),
    '命中 code 时引导到大纲 Tab');
  ok(/else if \(info\.detail\.includes\('大纲'\)\)/.test(seg), '后端未上线时仍能靠文案兜底');
});

test('R20：dramaErrInfo 带 code（三种来源）', () => {
  strictEqual(dramaErrInfo({ status: 422, code: 'STAGE_PREREQUISITE_MISSING', detail: 'x' }).code,
    'STAGE_PREREQUISITE_MISSING');
  strictEqual(dramaErrInfo({ status: 409 }).code, '', '没有 code 时是空串（不是 undefined）');
  const lib = read(DRAMA);
  ok(/code: String\(err\?\.code \|\| ''\)/.test(lib), 'lib 里 code 兜底成空串');
});

// ================= 4. LoginPage 死逻辑已删 =================
test('R20：LoginPage 的 401/密码/用户名 分支两边同文案 → 死逻辑已删', () => {
  const src = read(LOGIN);
  ok(!/msg\.includes\('401'\)/.test(src), 'LoginPage 不再匹配 401 文案');
  ok(!/includes\('密码'\)/.test(src), 'LoginPage 不再匹配密码文案');
  // 登录失败统一一句话
  ok(/setErr\('登录失败'\)/.test(src), '统一提示「登录失败」');
});

test('R20：镜像与源码都不允许「裸 JSON 报错」', () => {
  const api = read(API);
  ok(!/msg \+= `: \$\{JSON\.stringify/.test(api), '不再拼接 JSON.stringify');
  // 校验数组那条仍给出中文（不是裸 JSON）
  ok(/字段|参数|必填/.test(api), '数组型 detail 仍有中文说明');
  // 现有测试镜像与库签名一致
  const mirror = read(STATUS_TEST);
  ok(/return \{ status, detail: raw\.replace/.test(mirror), 'drama-status 镜像同步');
  ok(/code: String\(err\?\.code \|\| ''\)/.test(mirror), '镜像也带 code');
});