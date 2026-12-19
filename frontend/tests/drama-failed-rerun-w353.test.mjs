/**
 * W353 失败集可重跑（前端）· 纯逻辑 + 源码契约回归。
 * 纯 node：`node --test tests/drama-failed-rerun-w353.test.mjs`
 *
 * 真实数据（生产库）：
 *  - 第 23 集 status=failed，error=…PrecheckBlocked…各镜时长合计 122 秒，与目标 90 秒偏差超过 ±5%…
 *  - 第 13 集 status=failed，但 text_status 仍为 scripted（所以状态点必须先判 failed）
 */
import { ok, strictEqual } from 'node:assert';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

const PAGE = new URL('../src/components/DramaWorkbenchPage.tsx', import.meta.url);
const LIB = new URL('../src/lib/drama.ts', import.meta.url);
const OVERVIEW = new URL('../src/components/DramaSeasonOverview.tsx', import.meta.url);
const read = u => readFileSync(u, 'utf8');

// ---------------- 镜像：canRunStage（与 lib/drama.ts 同步） ----------------
const STAGE_PREV_STATUS = {
  outline: 'draft', script: 'draft', assets: 'scripted', shots: 'assets_ready',
  tts: 'shots_ready', video: 'voiced', compose: 'voiced',
};
const FAILED_RERUN_STAGES = ['script'];
function canRunStage(stage, ep, hasOutline = true, failedStage = null) {
  if (stage === 'outline') return true;
  if (!hasOutline) return false;
  if (!ep) return false;
  const st = String(ep.status || '');
  if (st === 'failed') {
    const retry = String(failedStage || '');
    return retry ? retry === stage : FAILED_RERUN_STAGES.includes(stage);
  }
  if (stage === 'video') return st === 'voiced';
  if (stage === 'compose') return st === 'voiced' || st === 'video_ready';
  return st === STAGE_PREV_STATUS[stage];
}

// ---------------- 镜像：episodeProgressMeta ----------------
const TEXT_READY = ['scripted', 'confirmed'];
function isTextReady(ep) { return TEXT_READY.includes(String(ep?.text_status || '')); }
function isFilmed(ep) {
  const m = String(ep?.media_status || '');
  if (m) return ['voiced', 'video_ready', 'composed', 'exported'].includes(m);
  return ['voiced', 'video_ready', 'composed', 'exported'].includes(String(ep?.status || ''));
}
function episodeProgressMeta(ep) {
  if (String(ep?.status || '') === 'failed') return { label: '已失败', tone: 'bad' };
  if (isFilmed(ep)) return { label: '已成片', tone: 'ok' };
  if (isTextReady(ep)) return { label: '已出本', tone: 'cold' };
  return { label: '待出本', tone: 'muted' };
}

// ---------------- 镜像：episodeFailureView ----------------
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

// 生产库原文（逐字取自 drama_episodes.error）
const REAL_EP23 = 'RuntimeError: 剧本生成失败：PrecheckBlocked: 第23集剧本自检未通过：第23集·镜合计：各镜时长合计 122 秒，与目标 90 秒偏差超过 ±5%（必须落在 85.5–94.5 秒）';
const REAL_EP13 = 'RuntimeError: 剧本生成失败：PrecheckBlocked: 第13集剧本自检未通过：第13集·4–34 秒窗口：本窗口（第 4–34 秒，涉及镜1、镜2、镜3、镜4）内对白 4 轮，超过上限 3 轮（超出 1 轮）；全集共 7 个 30 秒窗口超限。请**拆场不拆镜**：把超出的对话分到下一场，镜数与单镜时长不变';

// ================= 1. failed 状态可直接重跑剧本 =================
test('W353-1：failed 集只放行失败阶段本身；其它阶段维持原校验，不被放宽', () => {
  // 批量文本失败不带 episode_id：前端退回「重跑剧本」（与后端兜底一致）
  ok(canRunStage('script', { status: 'failed' }), '失败集默认可重跑剧本');
  ok(canRunStage('script', { status: 'failed' }, true, 'script'), '失败阶段=script 时可重跑');
  ok(!canRunStage('assets', { status: 'failed' }, true, 'script'), '失败在剧本时不能跳去设定');
  // W352 后端口径：媒体阶段失败也可以重跑失败的那个阶段
  ok(canRunStage('assets', { status: 'failed' }, true, 'assets'), '失败阶段=assets 时可重跑设定');
  ok(!canRunStage('script', { status: 'failed' }, true, 'assets'), '失败在设定时不能先重跑剧本');
  ok(canRunStage('tts', { status: 'failed' }, true, 'tts'), '失败阶段=tts 时可重跑配音');
  ok(!canRunStage('script', { status: 'failed' }, false), '没有大纲时仍不可执行');
  ok(!canRunStage('tts', { status: 'failed' }), '无失败阶段记录时不能跳过剧本直接配音');
  ok(!canRunStage('video', { status: 'failed' }), '无失败阶段记录时不能跳过前置直接出视频');

  // 非失败态维持原校验（不能被同一个分支带偏）
  ok(canRunStage('script', { status: 'draft' }));
  ok(!canRunStage('script', { status: 'scripted' }));
  ok(canRunStage('assets', { status: 'scripted' }));
  ok(!canRunStage('assets', { status: 'draft' }));
  ok(canRunStage('shots', { status: 'assets_ready' }));
  ok(!canRunStage('shots', { status: 'scripted' }));
  ok(canRunStage('tts', { status: 'shots_ready' }));
  ok(canRunStage('video', { status: 'voiced' }));
  ok(!canRunStage('video', { status: 'shots_ready' }));
  ok(canRunStage('compose', { status: 'voiced' }));
  ok(canRunStage('compose', { status: 'video_ready' }));
});

test('W353-1：lib 里的失败放行分支写在状态分支之前，且只放行剧本', () => {
  const lib = read(LIB);
  ok(/export const FAILED_RERUN_STAGES: DramaStage\[\] = \['script'\];/.test(lib), '兜底只放行 script');
  ok(/return retry \? retry === stage : FAILED_RERUN_STAGES\.includes\(stage\)/.test(lib), 'failed 分支优先用失败阶段');
  const seg = lib.slice(lib.indexOf('export function canRunStage'), lib.indexOf('export function sourceLabel'));
  ok(seg.indexOf("if (st === 'failed')") < seg.indexOf("if (stage === 'video')"), 'failed 分支先于 video/compose 分支');
});

test('W353-1：页面从本集 failed 任务 / 错误原文推出失败阶段（与后端同源）', () => {
  const src = read(PAGE);
  const seg = src.slice(src.indexOf('const failedStage: DramaStage | null'), src.indexOf('const canComposeFull'));
  ok(/t\.episode_id === epId && t\.status === 'failed'/.test(seg), '优先看本集失败任务（后端也是这条）');
  ok(/PrecheckBlocked\|ValidationError/.test(seg), '批量文本失败退回错误原文判断剧本');
  ok(/STEPS\.some\(s => s\.stage === st\)/.test(seg), '只认页面真实存在的阶段');
});

// ================= 2. 按钮可点 + 说清缺什么 =================
test('W353-2：不再用「前置阶段未完成」兜底，禁用必须说清缺什么', () => {
  const src = read(PAGE);
  ok(!/前置阶段未完成/.test(src), '笼统兜底已删除');
  ok(/需先完成「\$\{need\}」/.test(src), '按前置阶段名给原因');
  ok(/REQUIRES_LABEL/.test(src), '前置文案来自 STAGE_REQUIRES_LABEL');
  const seg = src.slice(src.indexOf('const stageEnabled ='), src.indexOf('/* ---------------- 各 Tab 内容'));
  ok(/canRunStage\('script', currentEp, hasOutline, failedStage\)/.test(seg), '剧本按钮按失败阶段判定');
  ok(/failedStage\).*本集是「\$\{stageLabel\(failedStage\)\}」阶段失败/s.test(seg) || /本集是「\$\{stageLabel\(failedStage\)\}」阶段失败/.test(seg), '其它阶段点名失败阶段');
  ok(/请先生成「大纲设定」，才能生成每集产物/.test(seg), '无大纲时指向大纲');
  ok(/本集已出片（\$\{stLabel\}），重跑视频会重新计费/.test(seg), '已出片要说重跑会重新计费');
  ok(/本集上次生成失败，请先重新生成本集剧本/.test(seg), '失败集指向剧本修复');
  ok(/已完成，无需重跑/.test(seg), '已越过该阶段时说清已完成');
});

test('W353-2：失败集按钮附近显示「上次失败：<可读原因>」', () => {
  const src = read(PAGE);
  ok(/data-last-failure/.test(src), '失败提示节点');
  ok(/上次失败：\{epFailure\.summary\}/.test(src), '显示人话原因');
  const seg = src.slice(src.indexOf('data-last-failure') - 700, src.indexOf('data-last-failure') + 200);
  ok(/<StageButton stage="script"/.test(seg), '提示就在剧本主按钮附近');
  ok(/epStatus === 'failed' && epFailure/.test(seg), '只在失败集显示');
});

test('W353-2：失败阶段重跑是付费重跑 → 走既有授权弹窗（理由必填），不裸提交', () => {
  const src = read(PAGE);
  ok(/if \(epStatus === 'failed'\) return true;/.test(src), 'failed 集任何阶段重跑都算付费重跑');
  const seg = src.slice(src.indexOf('const runStageWithAuth'), src.indexOf('// 各阶段按钮可用性'));
  ok(/const failedRetry = epStatus === 'failed';/.test(seg), '失败重跑单独文案');
  ok(/本集上次「\$\{stageLabel\(stage\)\}」失败/.test(seg), '弹窗说明是重跑上次失败的阶段');
  ok(/askAuth\(\{/.test(seg) && /run: payload => submitStage\(stage, \{ \.\.\.opts, auth: payload \}\)/.test(seg), '理由随提交带给后端');
});

// ================= 3. 人话 + 折叠原文 =================
test('W353-3：第 23 集原文 → 一句人话（镜头总时长 122 秒超出 90±5%）', () => {
  const v = episodeFailureView(REAL_EP23);
  strictEqual(v.kind, 'script_precheck');
  strictEqual(v.summary, '本集剧本自检没通过：镜头总时长 122 秒，超出 90±5%（85.5–94.5 秒）');
  strictEqual(v.detail, REAL_EP23, '原文逐字保留给「查看技术细节」');
  ok(!/PrecheckBlocked|RuntimeError/.test(v.summary), '人话里不出现机器串');
});

test('W353-3：历史批次「100 秒 / 10%」没有给出区间时按目标算出允许区间', () => {
  const raw = 'RuntimeError: 剧本生成失败：PrecheckBlocked: 第7集剧本自检未通过：第7集·镜合计：各镜时长合计 100 秒，与目标 90 秒偏差超过 10%';
  const v = episodeFailureView(raw);
  strictEqual(v.summary, '本集剧本自检没通过：镜头总时长 100 秒，超出 90±10%（81–99 秒）');
  strictEqual(v.detail, raw);
});

test('W353-3：对白轮次超限也能翻成人话，并保留拆场建议', () => {
  const v = episodeFailureView(REAL_EP13);
  strictEqual(v.kind, 'script_precheck');
  ok(v.summary.startsWith('本集剧本自检没通过：第 4–34 秒窗口内对白 4 轮（涉及镜1、镜2、镜3、镜4）'), '窗口、涉及镜号与轮次');
  ok(/超过上限 3 轮（超出 1 轮）/.test(v.summary), '上限');
  ok(/全集共 7 个窗口超限/.test(v.summary), '全集超限窗口数');
  ok(/拆场不拆镜/.test(v.summary), '保留可执行建议');
});

test('W353-3：认不出的错误不丢内容；没有错误返回 null', () => {
  strictEqual(episodeFailureView(null), null);
  strictEqual(episodeFailureView('   '), null);
  const v = episodeFailureView('RuntimeError: 剧本生成失败：TimeoutError: 模型 300s 超时');
  strictEqual(v.kind, 'script');
  strictEqual(v.summary, '本集剧本生成失败：TimeoutError: 模型 300s 超时');
  strictEqual(v.detail, 'RuntimeError: 剧本生成失败：TimeoutError: 模型 300s 超时');
  const o = episodeFailureView('磁盘已满');
  strictEqual(o.kind, 'other');
  strictEqual(o.summary, '本集生成失败：磁盘已满');
});

test('W353-3：红条同屏，原文折叠默认收起', () => {
  const src = read(PAGE);
  ok(/data-failure-notice/.test(src), '失败红条');
  ok(/查看技术细节/.test(src), '折叠标题');
  const seg = src.slice(src.indexOf('function EpisodeFailureNotice'), src.indexOf('function ErrorLine'));
  ok(/<details className="mt-1" data-failure-details>/.test(seg), 'details 默认收起（无 open）');
  ok(!/<details[^>]*\bopen\b/.test(seg), '不得默认展开');
  ok(/data-failure-raw/.test(seg), '技术原文节点');
  ok(/\{epFailure && <EpisodeFailureNotice view=\{epFailure\} \/>\}/.test(src), '用新红条替换裸 ErrorLine');
});

// ================= 4. 抽屉 / 总览 失败状态点 =================
test('W353-4：抽屉与下拉用「已失败」红点（先于已出本/已成片）', () => {
  strictEqual(episodeProgressMeta({ status: 'failed', text_status: 'scripted' }).label, '已失败', '文本就绪也要先显示失败');
  strictEqual(episodeProgressMeta({ status: 'failed' }).tone, 'bad');
  strictEqual(episodeProgressMeta({ status: 'scripted', text_status: 'scripted' }).label, '已出本');
  strictEqual(episodeProgressMeta({ status: 'composed', media_status: 'composed' }).label, '已成片');
  const lib = read(LIB);
  ok(/if \(String\(ep\?\.status \|\| ''\) === 'failed'\) return \{ label: '已失败', tone: 'bad' \};/.test(lib), '失败判定在 isFilmed 之前');
  const src = read(PAGE);
  ok(/episodeProgressMeta\(e as any\)/.test(src), '抽屉与下拉共用同一状态来源');
});

test('W353-4：总览行带 failed 字段，失败集有红点 + 「已失败」', () => {
  const lib = read(LIB);
  ok(/const failed = String\(e\.status \|\| ''\) === 'failed';/.test(lib), 'overviewRow 判定 failed');
  ok(/status: pickStr\(e\.status\),/.test(lib), 'overviewRow 保留原始状态');
  ok(/failed,/.test(lib) && /error: epError,/.test(lib), 'overviewRow 透出 failed / error');
  const ov = read(OVERVIEW);
  ok(/data-episode-failed-dot/.test(ov), '集号旁失败状态点');
  ok(/data-episode-failed/.test(ov), '失败列的「已失败」');
  ok(/rows\.filter\(r => r\.failed \|\| r\.failure\)/.test(ov), '失败计数含 status=failed');
});
