/**
 * W360 总览失败原因复用详情页人话解析（前端）· 纯逻辑 + 源码契约回归。
 * 纯 node：`node --test tests/drama-overview-failure-w360.test.mjs`
 *
 * 用户要求：同一集的失败原因，详情页与总览必须逐字相同。
 * 后端 W355 起 `episode_brief` 带 `error`，且 failed 集的 failure 由集级 error 生成。
 */
import { ok, strictEqual } from 'node:assert';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

const LIB = new URL('../src/lib/drama.ts', import.meta.url);
const OVERVIEW = new URL('../src/components/DramaSeasonOverview.tsx', import.meta.url);
const PAGE = new URL('../src/components/DramaWorkbenchPage.tsx', import.meta.url);
const read = u => readFileSync(u, 'utf8');

function pickStr(v) { return (typeof v === 'string' && v.trim()) ? v.trim() : ''; }

// ---------------- 镜像：episodeFailureView（与 lib/drama.ts 同步） ----------------
const FAILURE_PREFIXES = [
  /^RuntimeError:\s*/,
  /^剧本生成失败[：:]\s*/,
  /^PrecheckBlocked:\s*/,
  /^第\s*\d+\s*集剧本自检未通过[：:]\s*/,
];
function stripFailurePrefixes(raw) {
  let out = raw.trim();
  for (let i = 0; i < 8; i++) {
    const before = out;
    for (const re of FAILURE_PREFIXES) out = out.replace(re, '');
    if (out === before) break;
  }
  return out.trim();
}
function episodeFailureView(raw) {
  const detail = String(raw ?? '').trim();
  if (!detail) return null;
  const body = stripFailurePrefixes(detail);
  const isPrecheck = /PrecheckBlocked|剧本自检未通过/.test(detail);
  const dur = body.match(
    /各镜时长合计\s*([\d.]+)\s*秒[，,]\s*与目标\s*([\d.]+)\s*秒偏差超过\s*±?([\d.]+)%(?:[（(]\s*必须落在\s*([\d.]+)\s*[–—\-~]\s*([\d.]+)\s*秒[）)])?/,
  );
  if (dur) {
    const target = Number(dur[2]);
    const pct = Number(dur[3]);
    const num = v => String(v.toFixed(1)).replace(/\.0$/, '');
    const lo = dur[4] ? dur[4] : num(target * (1 - pct / 100));
    const hi = dur[5] ? dur[5] : num(target * (1 + pct / 100));
    return {
      kind: 'script_precheck',
      summary: `本集剧本自检没通过：镜头总时长 ${dur[1]} 秒，超出 ${dur[2]}±${dur[3]}%（${lo}–${hi} 秒）`,
      detail,
    };
  }
  const dlgWin = body.match(
    /本窗口（第\s*([\d.]+)\s*[–—\-~]\s*([\d.]+)\s*秒[，,]\s*涉及([^）]+)）内对白\s*(\d+)\s*轮[，,]\s*超过上限\s*(\d+)\s*轮[（(]超出\s*(\d+)\s*轮[）)][；;]\s*全集共\s*(\d+)\s*个\s*30\s*秒窗口超限/,
  );
  if (dlgWin) {
    return {
      kind: 'script_precheck',
      summary: `本集剧本自检没通过：第 ${dlgWin[1]}–${dlgWin[2]} 秒窗口内对白 ${dlgWin[4]} 轮（涉及${dlgWin[3].trim()}），超过上限 ${dlgWin[5]} 轮（超出 ${dlgWin[6]} 轮），全集共 ${dlgWin[7]} 个窗口超限。建议拆场不拆镜：把超出的对话分到下一场，镜数与单镜时长不变`,
      detail,
    };
  }
  const dlg = body.match(
    /本窗口（([^）]+)）内对白\s*(\d+)\s*轮[，,]\s*超过上限\s*(\d+)\s*轮[（(]超出\s*(\d+)\s*轮[）)][；;]\s*全集共\s*(\d+)\s*个\s*30\s*秒窗口超限/,
  );
  if (dlg) {
    return {
      kind: 'script_precheck',
      summary: `本集剧本自检没通过：${dlg[1]}，对白 ${dlg[2]} 轮，超过上限 ${dlg[3]} 轮（超出 ${dlg[4]} 轮），全集共 ${dlg[5]} 个窗口超限。建议拆场不拆镜：把超出的对话分到下一场，镜数与单镜时长不变`,
      detail,
    };
  }
  if (isPrecheck) return { kind: 'script_precheck', summary: `本集剧本自检没通过：${body}`, detail };
  if (/剧本/.test(detail)) return { kind: 'script', summary: `本集剧本生成失败：${body}`, detail };
  return { kind: 'other', summary: `本集生成失败：${body}`, detail };
}

// ---------------- 镜像：overviewRow / overviewFailureText ----------------
function overviewRow(ep) {
  const e = ep || {};
  const f = (e.failure && typeof e.failure === 'object') ? e.failure : null;
  const stalled = pickStr(e.stalled_at_episode);
  const epError = pickStr(e.error);
  const failed = String(e.status || '') === 'failed';
  const ownFailure = failed && epError
    ? { phase: f ? pickStr(f.phase) : '', reason: epError, since: f ? pickStr(f.since) : '' }
    : (f && (!stalled || stalled === String(e.id || '')) ? f : null);
  return {
    id: String(e.id || ''), idx: Number(e.idx) || 0,
    episodeNumber: Number(e.episode_number) || Number(e.idx) || 0,
    title: pickStr(e.title), status: pickStr(e.status), failed, error: epError,
    textState: pickStr(e.text_state), mediaState: pickStr(e.media_state),
    failure: ownFailure,
    stalledAtEpisodeId: stalled,
  };
}
function overviewFailureText(f) {
  const v = episodeFailureView(f?.reason);
  return v ? { text: v.summary, raw: v.detail } : null;
}

// 生产库真实 brief（2026-12-19 实测，逐字）
const EP7 = {
  id: 'ep_81311e1c6c7243b0', idx: 7, episode_number: 7, title: '三天期限？你心里可不是这么说的',
  status: 'failed', text_state: 'failed', media_state: 'failed',
  stalled_at_episode: 'ep_4a83f4dc69c04092',
  error: 'RuntimeError: 剧本生成失败：PrecheckBlocked: 第7集剧本自检未通过：第7集·37–67 秒窗口：本窗口（第 37–67 秒，涉及镜4、镜5、镜6、镜7）内对白 4 轮，超过上限 3 轮（超出 1 轮）；全集共 7 个 30 秒窗口超限。请**拆场不拆镜**：把超出的对话分到下一场，镜数与单镜时长不变',
  failure: { phase: null, reason: 'RuntimeError: 剧本生成失败：PrecheckBlocked: 第7集剧本自检未通过：第7集·37–67 秒窗口：本窗口（第 37–67 秒，涉及镜4、镜5、镜6、镜7）内对白 4 轮，超过上限 3 轮（超出 1 轮）；全集共 7 个 30 秒窗口超限。请**拆场不拆镜**：把超出的对话分到下一场，镜数与单镜时长不变', since: '2026-12-18T23:42:54Z' },
};
const EP13 = {
  id: 'ep_677b202fe92242fb', idx: 13, episode_number: 13, title: '他也在查同一件事',
  status: 'failed', text_state: 'failed', media_state: 'failed',
  stalled_at_episode: 'ep_4a83f4dc69c04092',
  error: 'RuntimeError: 剧本生成失败：PrecheckBlocked: 第13集剧本自检未通过：第13集·4–34 秒窗口：本窗口（第 4–34 秒，涉及镜1、镜2、镜3、镜4）内对白 4 轮，超过上限 3 轮（超出 1 轮）；全集共 7 个 30 秒窗口超限。请**拆场不拆镜**：把超出的对话分到下一场，镜数与单镜时长不变',
  failure: { phase: null, reason: 'RuntimeError: 剧本生成失败：PrecheckBlocked: 第13集剧本自检未通过：第13集·4–34 秒窗口：本窗口（第 4–34 秒，涉及镜1、镜2、镜3、镜4）内对白 4 轮，超过上限 3 轮（超出 1 轮）；全集共 7 个 30 秒窗口超限。请**拆场不拆镜**：把超出的对话分到下一场，镜数与单镜时长不变', since: '2026-12-18T23:42:54Z' },
};
const EP23 = {
  id: 'ep_4a83f4dc69c04092', idx: 23, episode_number: 23, title: '收店逼签，我拆穿假债听见他心虚',
  status: 'failed', text_state: 'failed', media_state: 'failed',
  stalled_at_episode: 'ep_4a83f4dc69c04092',
  error: 'RuntimeError: 剧本生成失败：PrecheckBlocked: 第23集剧本自检未通过：第23集·镜合计：各镜时长合计 122 秒，与目标 90 秒偏差超过 ±5%（必须落在 85.5–94.5 秒）',
  failure: { phase: 'script', reason: 'RuntimeError: 剧本生成失败：PrecheckBlocked: 第23集剧本自检未通过：第23集·镜合计：各镜时长合计 122 秒，与目标 90 秒偏差超过 ±5%（必须落在 85.5–94.5 秒）', since: '2026-12-18T23:42:54Z' },
};

// ================= 1. 两处逐字相同（用户明确要求） =================
test('W360-1：第 23 集详情与总览的失败原因逐字相同', () => {
  const detail = episodeFailureView(EP23.error);           // 详情页红条读 epDetail.error
  const overview = overviewFailureText(overviewRow(EP23).failure); // 总览读 brief.failure.reason
  strictEqual(overview.text, detail.summary, '总览人话必须等于详情人话');
  strictEqual(overview.text, '本集剧本自检没通过：镜头总时长 122 秒，超出 90±5%（85.5–94.5 秒）');
  strictEqual(overview.raw, detail.detail, '原文也逐字一致（tooltip 用）');
  strictEqual(overview.raw, EP23.error);
});

test('W360-1：第 7 / 13 集 phase=None 仍给出人话（不退化成只剩「已失败」）', () => {
  const ep7 = overviewFailureText(overviewRow(EP7).failure);
  strictEqual(ep7.text, episodeFailureView(EP7.error).summary);
  strictEqual(ep7.text, '本集剧本自检没通过：第 37–67 秒窗口内对白 4 轮（涉及镜4、镜5、镜6、镜7），超过上限 3 轮（超出 1 轮），全集共 7 个窗口超限。建议拆场不拆镜：把超出的对话分到下一场，镜数与单镜时长不变');

  const ep13 = overviewFailureText(overviewRow(EP13).failure);
  strictEqual(ep13.text, episodeFailureView(EP13.error).summary);
  strictEqual(ep13.text.startsWith('本集剧本自检没通过：第 4–34 秒窗口内对白 4 轮（涉及镜1、镜2、镜3、镜4）'), true);
  ok(!/^已失败$/.test(ep13.text), '不能只剩状态标签');
});

test('W360-1：总览使用集级 error，不被更旧的季游标覆盖', () => {
  const brief = { ...EP23, failure: { phase: 'script', reason: '第23集·各镜时长合计 110 秒，与目标 90 秒偏差超过 10%', since: '2026-12-18T20:52:58Z' } };
  const row = overviewRow(brief);
  strictEqual(row.error, EP23.error, 'error 透出到行');
  strictEqual(overviewFailureText(row.failure).text, '本集剧本自检没通过：镜头总时长 122 秒，超出 90±5%（85.5–94.5 秒）', '用 122 秒的新事实');
  ok(!/110/.test(overviewFailureText(row.failure).text), '旧游标的 110 秒不能出现');
});

test('W360-1：非 failed 集不显示别集的季级失败（W344 语义保留）', () => {
  const r = overviewRow({ id: 'ep1', idx: 1, status: 'scripted', text_state: 'ready', stalled_at_episode: 'ep23', failure: { phase: 'script', reason: '第23集旧原因' } });
  strictEqual(r.failure, null);
  strictEqual(overviewFailureText(r.failure), null);
  // 停点就在本集、且不是 failed：仍显示（保留原有兜底）
  ok(overviewFailureText(overviewRow({ id: 'ep23', idx: 23, stalled_at_episode: 'ep23', failure: { phase: 'script', reason: '原因' } }).failure));
});

// ================= 2. 源码契约：总览不另写解析 =================
test('W360-2：总览复用 overviewFailureText；原文只进 title，不铺单元格', () => {
  const ov = read(OVERVIEW);
  ok(/overviewFailureText\(r\.failure\)/.test(ov), '总览调用共用解析');
  ok(/title=\{failureView\.raw\}/.test(ov), '原文放 tooltip');
  ok(/data-overview-failure/.test(ov), '失败文本节点');
  ok(/data-overview-failure-row/.test(ov), '整行宽的人话子行（1440 下失败列太窄）');
  ok(/colSpan=\{8\}/.test(ov), '子行跨全表宽');
  ok(!/formatFailure/.test(ov), '不再用原始串格式化函数');
  ok(!/RuntimeError/.test(ov), '组件里不硬编码机器串');

  const lib = read(LIB);
  ok(/export function overviewFailureText/.test(lib), '共用入口在 lib');
  ok(/const v = episodeFailureView\(f\?\.reason\);/.test(lib), '内部就是详情页那个解析函数');
  ok(!/export function formatFailure/.test(lib), '旧的原始串格式化函数已删除，避免再被误用');
});

test('W360-2：详情页仍在用同一个解析函数（两处同源）', () => {
  const src = read(PAGE);
  ok(/episodeFailureView\(epDetail\?\.error\)/.test(src), '详情红条');
  ok(/上次失败：\{epFailure\.summary\}/.test(src), '按钮旁同一个 summary');
  ok(/<EpisodeFailureNotice view=\{epFailure\} \/>/.test(src), '同一个红条组件');
});