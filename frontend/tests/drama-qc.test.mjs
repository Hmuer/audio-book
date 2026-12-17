/**
 * W305 成片三态（完备性 × 质量）+ 分镜表对账 · 纯逻辑回归。
 * 纯 node：`node --test tests/drama-qc.test.mjs`
 * 逻辑与 frontend/src/lib/drama.ts 同源（内联镜像 + 源码层断言）。
 */
import { deepStrictEqual, ok, strictEqual } from 'node:assert';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

const LIB = new URL('../src/lib/drama.ts', import.meta.url);
const PAGE = new URL('../src/components/DramaWorkbenchPage.tsx', import.meta.url);
const read = u => readFileSync(u, 'utf8');

// ---------- 镜像 ----------
const QC_STATUS_META = {
  incomplete: { label: '未齐件', tone: 'warn', hint: '未完成（缺件）：必备件不齐，先补齐再谈质量' },
  blocked: { label: '有阻断', tone: 'bad', hint: '质量检查不通过（如画面不合格），不可放行' },
  pass: { label: '通过', tone: 'ok', hint: '无缺件、无阻断' },
  unknown: { label: '未知', tone: 'muted', hint: '质检没跑成或没有报告，不得当成通过' },
};
const QC_DOWNLOAD_BLOCKED = {
  incomplete: '成片缺件（见下方缺件清单），未通过完备性检查，禁止下载',
  blocked: '质检有阻断（画面不合格等），请先修复后再下载',
  unknown: '没有当前质检报告或质检未得出结论，无法确认成片完整，禁止下载',
  pass: '',
};
const QC_UNKNOWN_STATUS_TEXT = '后端返回了未登记的三态取值';
function qcStatusMeta(status) {
  const key = String(status ?? '').trim();
  const hit = QC_STATUS_META[key];
  if (hit) return { key, ...hit };
  if (!key) return { key: 'unknown', ...QC_STATUS_META.unknown };
  return { key: 'unknown', ...QC_STATUS_META.unknown, unknownEnum: key, hint: `${QC_UNKNOWN_STATUS_TEXT}（${key}）` };
}
function qcStatusOfReport(resp) {
  if (!resp || resp.status !== 'ok' || !resp.report) return 'unknown';
  const overall = resp.report.overall;
  if (!overall || typeof overall !== 'object') return 'unknown';
  const st = String(overall.status || '');
  if (st === 'incomplete' || st === 'blocked' || st === 'unknown' || st === 'pass') return st;
  if (overall.blocking) return 'blocked';
  if (overall.unknown) return 'unknown';
  if ('blocking' in overall || 'unknown' in overall) return 'pass';
  return 'unknown';
}
const canDownloadByQc = qc => qc === 'pass';
const MISSING_KIND_LABEL = { compose_video: '成片视频', subtitles: '字幕', shot_parse: '分镜解析结果', shot_video: '每镜视频段' };
function parseMissingItems(list) {
  const arr = Array.isArray(list) ? list : [];
  return arr.filter(x => !!x && typeof x === 'object').map(x => {
    const kind = String(x.kind ?? '').trim();
    return {
      kind,
      label: String(x.label || MISSING_KIND_LABEL[kind] || kind || '未知缺件'),
      expected: Number.isFinite(Number(x.expected)) ? Number(x.expected) : null,
      actual: Number.isFinite(Number(x.actual)) ? Number(x.actual) : null,
      sourceOfTruth: String(x.source_of_truth || ''),
      message: String(x.message || ''),
      level: String(x.level || ''),
    };
  });
}
function missingCountText(m) {
  const e = m.expected == null ? '—' : String(m.expected);
  const a = m.actual == null ? '—' : String(m.actual);
  return `应有 ${e} / 实际 ${a}`;
}
function expectedShotsOf(snapshot) {
  if (!snapshot || typeof snapshot !== 'object') return null;
  const d = Number(snapshot.declared_shots);
  if (Number.isFinite(d) && d > 0) return Math.floor(d);
  const e = Number(snapshot.expected_shots);
  if (Number.isFinite(e) && e > 0) return Math.floor(e);
  return null;
}
function shotParseState(shotCount, snapshot, sceneCount) {
  const actual = Number.isFinite(Number(shotCount)) ? Math.max(0, Math.floor(Number(shotCount))) : 0;
  const scenes = Number.isFinite(Number(sceneCount)) ? Math.max(0, Math.floor(Number(sceneCount))) : 0;
  const expected = expectedShotsOf(snapshot);
  if (actual === 0) {
    if (expected != null && expected > 0) return { kind: 'parsed_zero', expected, scenes };
    if (scenes > 0) return { kind: 'parsed_zero', expected: null, scenes };
    return { kind: 'not_generated' };
  }
  if (expected != null && actual < expected) return { kind: 'partial', expected, actual, missing: expected - actual };
  return { kind: 'ok', expected, actual };
}
function parsedZeroText(state) {
  if (state.expected != null) return `分镜已生成但解析出 0 条分镜：生成时声明 ${state.expected} 镜，落库 0 镜。请重解析`;
  return `分镜已生成但解析出 0 条分镜：有 ${state.scenes} 场正文，落库 0 镜。请重解析`;
}
const shotMismatchText = (e, a) => `分镜表对账不一致：应有 ${e} 镜 / 解析到 ${a} 镜（缺 ${e - a} 镜）`;

// ================= 1. 四态中文，绝不显示英文 =================
test('R1：三态四值全有中文，页面不出现英文枚举', () => {
  strictEqual(qcStatusMeta('incomplete').label, '未齐件');
  strictEqual(qcStatusMeta('blocked').label, '有阻断');
  strictEqual(qcStatusMeta('pass').label, '通过');
  strictEqual(qcStatusMeta('unknown').label, '未知');
  // 四种语义色两两不同
  const tones = ['incomplete', 'blocked', 'pass', 'unknown'].map(k => qcStatusMeta(k).tone);
  strictEqual(new Set(tones).size, 4, `四种颜色必须互不相同：${tones.join(',')}`);
  // 每个状态都有可读解释
  for (const k of ['incomplete', 'blocked', 'pass', 'unknown']) ok(qcStatusMeta(k).hint.length > 4, k);
  // 未登记取值：不显英文、不静默当 pass
  const weird = qcStatusMeta('some_new_state');
  strictEqual(weird.key, 'unknown');
  ok(weird.hint.includes('some_new_state'), '未登记取值要在说明里带上原名');
  strictEqual(qcStatusMeta('').label, '未知');
  strictEqual(qcStatusMeta(null).label, '未知');
  // 源码层：页面不直接渲染原始枚举
  const src = read(PAGE);
  // W308：横幅文案来自 inspectionView（终检结果 → 中文 + 语义色），不再直接用 QC_STATUS_META
  ok(/<QcBanner view=\{inspView\}/.test(src), '横幅文案来自 inspectionView');
  ok(/\{view\.label\}/.test(src), '横幅标题用视图里的中文标签');
  ok(/qcStatusMeta/.test(read(LIB)), 'lib 里要有同源函数');
  ok(/inspectionView/.test(read(LIB)), 'lib 里要有 inspectionView');
});

// ================= 2. 完备性 vs 质量两层分开 =================
test('R2：缺件只决定 incomplete，阻断只决定 blocked（78/84 不得被当成未齐件）', () => {
  // 有缺件 + 同时有阻断 → incomplete 优先（后端 overall_from_gates 口径）
  strictEqual(qcStatusOfReport({ status: 'ok', report: { overall: { status: 'incomplete', missing_items: [{ kind: 'compose_video' }] } } }), 'incomplete');
  // 无缺件、有阻断 → blocked（真实样本 78 手部崩坏 / 84 账本缺失）
  strictEqual(qcStatusOfReport({ status: 'ok', report: { overall: { status: 'blocked', missing_items: [] } } }), 'blocked');
  // 媒体全齐、质检通过 → pass
  strictEqual(qcStatusOfReport({ status: 'ok', report: { overall: { status: 'pass', missing_items: [] } } }), 'pass');
  // 提示文案要能区分两层
  ok(qcStatusMeta('incomplete').hint.includes('缺件'));
  ok(qcStatusMeta('blocked').hint.includes('质量'));
  ok(!qcStatusMeta('blocked').hint.includes('缺件'), '「有阻断」的说明里不得出现缺件，避免混成一层');
});

// ================= 3. 报告缺失 / 旧报告 =================
test('R3：无报告 → unknown（不当 pass）；旧报告按 blocking/unknown 兼容', () => {
  strictEqual(qcStatusOfReport(null), 'unknown');
  strictEqual(qcStatusOfReport(undefined), 'unknown');
  strictEqual(qcStatusOfReport({ status: 'missing', report: null }), 'unknown', '历史无报告 = unknown，不是 pass');
  strictEqual(qcStatusOfReport({ status: 'ok', report: null }), 'unknown');
  strictEqual(qcStatusOfReport({ status: 'ok', report: {} }), 'unknown');
  // 旧报告（W304 之前）
  strictEqual(qcStatusOfReport({ status: 'ok', report: { overall: { blocking: true } } }), 'blocked');
  strictEqual(qcStatusOfReport({ status: 'ok', report: { overall: { blocking: false, unknown: true } } }), 'unknown');
  strictEqual(qcStatusOfReport({ status: 'ok', report: { overall: { blocking: false, unknown: false } } }), 'pass');
  strictEqual(qcStatusOfReport({ status: 'ok', report: { overall: {} } }), 'unknown', '空 overall 不得当 pass');
  // 下载闸门：只有 pass 放行
  ok(canDownloadByQc('pass'));
  for (const k of ['incomplete', 'blocked', 'unknown']) {
    strictEqual(canDownloadByQc(k), false, k);
    ok(QC_DOWNLOAD_BLOCKED[k].length > 6, `${k} 必须有可读的禁用原因`);
  }
  strictEqual(QC_DOWNLOAD_BLOCKED.pass, '');
});

// ================= 4. 分镜表对账 =================
test('R4：应有的镜数只认生成时快照；declared 优先，回退 expected，缺失为 null', () => {
  strictEqual(expectedShotsOf({ declared_shots: 8, expected_shots: 6 }), 8);
  strictEqual(expectedShotsOf({ declared_shots: null, expected_shots: 6 }), 6);
  strictEqual(expectedShotsOf({}), null);
  strictEqual(expectedShotsOf(null), null);
  strictEqual(expectedShotsOf({ declared_shots: 0 }), null, '0 不算「有声明」');
  strictEqual(expectedShotsOf({ declared_shots: 'x', expected_shots: -1 }), null);
});

test('R4：解析 0 条与「真的没生成」必须能区分', () => {
  // 剧本在、快照声明 8 镜、落库 0 → parsed_zero
  const z = shotParseState(0, { declared_shots: 8 }, 3);
  strictEqual(z.kind, 'parsed_zero');
  strictEqual(z.expected, 8);
  ok(parsedZeroText(z).includes('解析出 0 条') && parsedZeroText(z).includes('8 镜'));
  // 无快照（旧数据）但有分场正文 → 也算数据事故
  const z2 = shotParseState(0, null, 3);
  strictEqual(z2.kind, 'parsed_zero');
  strictEqual(z2.expected, null);
  ok(parsedZeroText(z2).includes('3 场正文'));
  // 真的什么都没生成 → not_generated（可以说「还没有分镜」）
  strictEqual(shotParseState(0, null, 0).kind, 'not_generated');
  strictEqual(shotParseState(0, {}, 0).kind, 'not_generated');
  // 两种文案不许相同
  ok(parsedZeroText({ expected: 8, scenes: 0 }) !== '还没有分镜，请先生成剧本');
});

test('R4：部分解析 → 应有 N / 解析到 M；对齐 → ok 并显示一致', () => {
  const p = shotParseState(5, { declared_shots: 8 }, 3);
  strictEqual(p.kind, 'partial');
  strictEqual(p.missing, 3);
  strictEqual(shotMismatchText(8, 5), '分镜表对账不一致：应有 8 镜 / 解析到 5 镜（缺 3 镜）');
  const okState = shotParseState(8, { declared_shots: 8 }, 3);
  strictEqual(okState.kind, 'ok');
  strictEqual(okState.expected, 8);
  // 没有快照但镜数 >0：无法判定，也算 ok（不能凭当前脚本编一个「应有」）
  const noSnap = shotParseState(4, null, 2);
  strictEqual(noSnap.kind, 'ok');
  strictEqual(noSnap.expected, null);
  // 解析比声明还多（生成后又手工加镜）→ 不算缺，不报红
  strictEqual(shotParseState(10, { declared_shots: 8 }, 3).kind, 'ok');
});

// ================= 5. 缺件清单 =================
test('R5：缺件清单逐项给 kind / 应有 / 实际 / 真值来源；缺数字不编', () => {
  const items = parseMissingItems([
    { kind: 'compose_video', label: '成片视频', expected: 1, actual: 0, source_of_truth: 'compose 文件可解码' },
    { kind: 'shot_parse', expected: 8, actual: 0, level: 'L0', message: '分镜表解析 0 条' },
    { kind: 'subtitles' },
    null,
    'junk',
  ]);
  strictEqual(items.length, 3, '非法项被丢弃');
  strictEqual(items[0].label, '成片视频');
  strictEqual(items[1].label, '分镜解析结果', '没给 label 时用中文兜底');
  strictEqual(items[1].level, 'L0');
  strictEqual(items[1].message, '分镜表解析 0 条');
  strictEqual(items[2].expected, null);
  strictEqual(missingCountText(items[2]), '应有 — / 实际 —', '缺数字显示「—」，不编 0');
  strictEqual(missingCountText(items[0]), '应有 1 / 实际 0');
  deepStrictEqual(parseMissingItems(null), []);
  deepStrictEqual(parseMissingItems('x'), []);
  // 四种 kind 都有中文
  for (const k of ['compose_video', 'subtitles', 'shot_parse', 'shot_video']) ok(MISSING_KIND_LABEL[k], k);
});

// ================= 6. 页面接线 =================
test('R6：成片 Tab 顶部有三态横幅；缺件清单可深链到集内阶段', () => {
  const src = read(PAGE);
  // 横幅在成片 Tab 最前
  const iTab = src.indexOf('const tabCompose = (');
  const iBanner = src.indexOf('<QcBanner');
  const iCompose = src.indexOf('合成与导出');
  ok(iTab > 0 && iBanner > iTab && iBanner < iCompose, '横幅必须在成片 Tab 顶部、合成卡片之前');
  // 终检明细逐项 + 深链（W308：item 来自 inspection.items，逐项带 state）
  ok(/data-missing-list="1"/.test(src), '缺件清单有稳定钩子');
  ok(/data-item-kind=\{m\.kind\} data-item-state=\{m\.state\}/.test(src), '逐项记录 kind 与 state');
  ok(/INSPECTION_STATE_LABEL\[m\.state\]/.test(src), '逐项显示中文 state（不甩英文枚举）');
  ok(/真值来源：\{m\.sourceOfTruth\}/.test(src), '逐项显示真值来源');
  ok(/onClick=\{\(\) => onJumpStage\(stage\)\}/.test(src), '缺件项可深链到对应阶段');
  ok(/function stageOfMissing/.test(src), 'kind → 阶段 的映射存在');
  // 深链会切 Tab 并写回地址栏
  ok(/setTab\(st\); syncHash\(\{ vol: volSeq, ep: currentEp\?\.idx, stage: st \}\)/.test(src), '深链要切 Tab 并写回 hash');
});

test('R6：下载按钮在三态非 pass 时禁用，原因就地显示（不只 toast）', () => {
  const src = read(PAGE);
  ok(/const qcBlocked = !view\.canDownload;/.test(src), '闸门只看 view.canDownload（与后端同源）');
  ok(/disabled=\{dlBusy \|\| actionDisabled\(frozen, 'download'\) \|\| qcBlocked\}/.test(src), '下载按钮要带 qcBlocked');
  ok(/data-download-blocked=\{view\.qc\}/.test(src), '禁用原因区块有稳定钩子');
  ok(/未放行下载：\{qcBlockReason\}/.test(src), '就地显示原因');
  // 预览也走同一个闸门（否则点预览会 409）
  ok(/disabled=\{qcBlocked\}[\s\S]{0,160}加载预览/.test(src), '预览按钮同样要拦');
  // 调用点必须把终检视图传进成片组件
  ok(/<ComposeOutputs[\s\S]{0,400}view=\{inspView\}/.test(src), '终检视图要传进成片组件');
});

test('R6：三处「还没有分镜」不再把「解析 0 条」显示成「没生成」', () => {
  const src = read(PAGE);
  // 分镜 / 视频 / 配音 三个 Tab 的空态都换成对账组件
  // 空态三处 + 「镜数有但少于声明」时的列表上方两处（配音 / 视频）
  strictEqual((src.match(/<ShotParseNotice state=\{shotParse\} \/>/g) || []).length, 5, '空态与列表上方都要走对账组件');
  ok(/data-parse-scope="tts"[\s\S]{0,120}<ShotParseNotice/.test(src), '配音列表上方要有对账行');
  ok(/data-parse-scope="video"[\s\S]{0,120}<ShotParseNotice/.test(src), '视频列表上方要有对账行');
  // 这句文案只允许出现在 not_generated 分支里（此时它是对的）
  strictEqual((src.match(/还没有分镜，请先生成剧本/g) || []).length, 1, '该文案只保留 not_generated 一处');
  const iNotGen = src.indexOf("state.kind === 'not_generated'");
  const iText = src.indexOf('还没有分镜，请先生成剧本');
  ok(iNotGen > 0 && iText > iNotGen, '「还没有分镜」必须是 not_generated 分支的输出，不能盖住解析 0 条');
  // 对账组件按状态分支
  ok(/state\.kind === 'not_generated'/.test(src) && /state\.kind === 'parsed_zero'/.test(src), '组件要按状态分支');
  ok(/data-parse="not-generated"/.test(src) && /data-parse=\{state\.kind\}/.test(src), '两种态各有稳定钩子（红条按 kind 动态标）');
  // shotParse 只认生成时快照
  ok(/epDetail\?\.scenes_snapshot/.test(src), '应有的镜数来自 scenes_snapshot');
});

test('R6：episodeStatusMeta 的 incomplete 有中文（否则页面直接显示英文）', () => {
  const lib = read(LIB);
  ok(/incomplete: \{ label: '未完成（缺件）', tone: 'warn' \}/.test(lib), 'EPISODE_STATUS 要有 incomplete');
  // 不能靠兜底显示英文：兜底只会原样返回 s
  ok(/EPISODE_STATUS\[String\(s \|\| ''\)\] \?\? \{ label: s \|\| '—'/.test(lib), '兜底仍是原样（所以必须显式登记）');
  // 后端 brief 的 qa_state.status 也是这四个值，共同中文
  for (const k of ['incomplete', 'blocked', 'unknown', 'pass']) {
    const meta = k === 'pass' ? '通过' : k === 'blocked' ? '有阻断' : k === 'unknown' ? '未知' : '未齐件';
    ok(QC_STATUS_META[k].label === meta, k);
  }
});

// ================= W308（R17）：终检结果 → 三态 + 历史未检 + 出路 =================

// --- mirror of lib/drama.ts inspectionView / isBlockingItem / INSPECTION_WHY / INSPECTION_NEXT ---
const INSPECTION_WHY = {
  script: '没有剧本正文，成片无从追溯，无法确认内容是否对应选题',
  shot_parse: '分镜没落库，成片与分镜表对不上，验收时无法逐镜核对',
  shot_image: '分镜图缺失，画面内容没有可复核的底稿',
  shot_video: '每镜视频不齐，成片可能是黑帧或占位画面',
  audio_track: '音轨缺失或损坏，成片会静音',
  subtitle: '字幕缺失或为空，成片无法交付给平台',
  final_video: '成片文件不存在或无法解码，下载出来也是坏文件',
  qa_report: '没有质检报告，无法确认画面质量，暂不放行',
  archive: '成片未归档，对象存储里没有可下载的副本',
};
const INSPECTION_NEXT = {
  script: '回「剧本」阶段重新生成本集剧本',
  shot_parse: '回「分镜」阶段重新解析分镜（别重跑整集）',
  shot_image: '回「分镜」阶段补生成缺图的分镜',
  shot_video: '回「视频」阶段补跑缺视频的镜',
  audio_track: '回「配音」阶段重配缺音轨的镜',
  subtitle: '重新合成完整版以生成字幕',
  final_video: '重新合成完整版',
  qa_report: '重新合成可补跑质检；若仍不放行，请联系维护补跑质检',
  archive: '联系维护处理归档（对象存储写入失败）',
};
const INSPECTION_STATE_LABEL = {
  missing: '缺失', defective: '损坏/不合格', unverifiable: '无法确认',
  legacy: '历史未检', present: '齐全', not_applicable: '不适用',
};
function isBlockingItem(item) {
  if (!item || item.required === false) return false;
  const st = String(item.state || '');
  return st === 'missing' || st === 'defective' || st === 'unverifiable';
}
function inspectionMissingItems(items) {
  const arr = Array.isArray(items) ? items : [];
  return arr.filter(x => isBlockingItem(x)).map(x => {
    const kind = String(x.kind || '');
    return {
      kind,
      label: String(x.label || kind || '未知必备件'),
      state: String(x.state || ''),
      message: String(x.message || ''),
      sourceOfTruth: String(x.source_of_truth || ''),
      why: INSPECTION_WHY[kind] || '该必备件不齐，成片无法确认可交付',
      next: String(x.action || INSPECTION_NEXT[kind] || '请联系维护处理'),
    };
  });
}
function inspectionView(insp) {
  const status = String(insp?.status || '');
  const known = status === 'blocked' || status === 'incomplete' || status === 'pass';
  const legacy = insp?.legacy === true;
  const all = inspectionMissingItems(insp?.items);
  const defects = all.filter(b => b.state === 'defective');
  const blockers = all.filter(b => b.state !== 'defective');
  const checkedAt = String(insp?.checked_at || '');
  if (!known) {
    return { status: 'incomplete', legacy: false, qc: 'incomplete', label: '未齐件', tone: 'warn',
             hint: '没有拿到终检结果（接口失败或尚未核验），按「未齐件」处理，暂不放行',
             canDownload: false, blockers: [], defects: [], checkedAt };
  }
  if (status === 'blocked') {
    return { status: 'blocked', legacy, qc: 'blocked', label: '有阻断', tone: 'bad',
             hint: '质检发现客观缺陷（画面损坏/不合格），修好之前不放行',
             canDownload: false, blockers, defects, checkedAt };
  }
  if (status === 'incomplete') {
    return { status: 'incomplete', legacy, qc: 'incomplete', label: '未齐件', tone: 'warn',
             hint: '必备件不齐或无法确认，补齐之前不放行',
             canDownload: false, blockers, defects, checkedAt };
  }
  if (legacy) {
    return { status: 'pass', legacy: true, qc: 'pass', label: '通过（历史未检）', tone: 'neutral',
             hint: '旧片没有质检报告/清单，按历史口径放行；这不等于质检通过，画面质量未经核验',
             canDownload: true, blockers, defects, checkedAt };
  }
  return { status: 'pass', legacy: false, qc: 'pass', label: '通过', tone: 'ok',
           hint: '必备件齐全、质检无阻断', canDownload: true, blockers, defects, checkedAt };
}
const REINSPECT_LABEL = '重新核验';
const REINSPECT_HINT = '重新核验只重新检查现有产物，不会生成质检报告；缺件仍会缺件';
const NO_REINSPECT_API_TEXT = '请联系维护补跑质检';

test('R17：终检四态（blocked/incomplete/pass/pass+legacy）语义分明，只有 pass 放行', () => {
  const blocked = inspectionView({ status: 'blocked', legacy: false, items: [
    { kind: 'final_video', label: '成片视频', required: true, state: 'defective', message: '画面损坏' },
  ] });
  strictEqual(blocked.label, '有阻断');
  strictEqual(blocked.tone, 'bad');
  strictEqual(blocked.canDownload, false);
  strictEqual(blocked.defects.length, 1);
  strictEqual(blocked.blockers.length, 0, '阻断不算缺件（不许把「有阻断」写成「成片缺件」）');

  const inc = inspectionView({ status: 'incomplete', legacy: false, items: [
    { kind: 'final_video', label: '成片视频', required: true, state: 'missing' },
  ] });
  strictEqual(inc.label, '未齐件');
  strictEqual(inc.tone, 'warn');
  strictEqual(inc.canDownload, false);

  const pass = inspectionView({ status: 'pass', legacy: false, items: [] });
  strictEqual(pass.label, '通过');
  strictEqual(pass.tone, 'ok');
  strictEqual(pass.canDownload, true);

  // 历史未检：闸门放行，但绝不能说「通过」
  const legacy = inspectionView({ status: 'pass', legacy: true, items: [
    { kind: 'qa_report', label: '质检报告', required: true, state: 'legacy' },
  ] });
  strictEqual(legacy.canDownload, true);
  ok(legacy.label.includes('历史未检'), `legacy 的标签必须点明历史未检：${legacy.label}`);
  ok(!/^通过$/.test(legacy.label), 'legacy 不得显示成「通过」');
  strictEqual(legacy.tone, 'neutral');
  ok(legacy.hint.includes('不等于质检通过'), legacy.hint);
  strictEqual(legacy.blockers.length, 0, 'legacy 不算缺件');
});

test('R17：没拿到终检结果 → 按未齐件处理且不放行（fail-closed）', () => {
  for (const v of [null, undefined, {}, { items: [] }]) {
    const x = inspectionView(v);
    strictEqual(x.canDownload, false, JSON.stringify(v));
    strictEqual(x.label, '未齐件');
  }
  // 未登记 status 也按未齐件
  strictEqual(inspectionView({ status: 'weird' }).canDownload, false);
  strictEqual(inspectionView({ status: 'weird' }).label, '未齐件');
});

test('R17：缺件项带「为什么重要」与「怎么办」；不把内部 kind 甩给用户', () => {
  const rows = inspectionMissingItems([
    { kind: 'qa_report', label: '质检报告', required: true, state: 'missing', message: '没有质检报告' },
    { kind: 'shot_video', required: true, state: 'unverifiable', message: '对象不存在' },
    { kind: 'archive', required: false, state: 'missing' },   // 非必需：不算
    { kind: 'script', required: true, state: 'present' },      // 齐全：不算
    { kind: 'audio_track', required: true, state: 'legacy' },  // 历史：不算
    { kind: 'shot_image', required: true, state: 'not_applicable' }, // 不适用：不算
  ]);
  strictEqual(rows.length, 2, '只保留 required 且 missing/defective/unverifiable 的');
  ok(rows[0].why.includes('质检报告'), rows[0].why);
  ok(!rows[0].why.includes('qa_report'), 'why 是人话，不是 kind');
  ok(rows[0].next.includes('联系维护'), rows[0].next);
  ok(rows[1].label === 'shot_video' || rows[1].label === '每镜视频段', rows[1].label);
  ok(rows[1].why.includes('黑帧') || rows[1].why.includes('视频'), rows[1].why);
  // 后端给了 action 就用后端的
  strictEqual(inspectionMissingItems([{ kind: 'subtitle', label: '字幕', required: true, state: 'missing', action: '后端自定义下一步' }])[0].next,
    '后端自定义下一步');
  // 状态有中文
  for (const k of ['missing', 'defective', 'unverifiable', 'legacy', 'present', 'not_applicable']) ok(INSPECTION_STATE_LABEL[k], k);
  // 九种 kind 都有 why 与 next（后端 9 项必备件）
  for (const k of ['script', 'shot_parse', 'shot_image', 'shot_video', 'audio_track', 'subtitle', 'final_video', 'qa_report', 'archive']) {
    ok(INSPECTION_WHY[k], `why 缺 ${k}`);
    ok(INSPECTION_NEXT[k], `next 缺 ${k}`);
  }
});

test('R17：横幅写清「缺的是什么 / 为什么重要 / 怎么办」，且给「重新核验」出路', () => {
  const src = read(PAGE);
  ok(/缺的是什么：\$\{view\.blockers\.map\(b => b\.label\)/.test(src), '横幅要列出缺的项');
  ok(/为什么重要：/.test(src), '横幅要说为什么重要');
  ok(/怎么办：/.test(src), '横幅要给下一步');
  ok(/REINSPECT_LABEL/.test(src) && /\{inspecting \? '核验中…' : REINSPECT_LABEL\}/.test(src), '要有「重新核验」按钮');
  // 接的是后端已有的 POST /inspect（不是自造的轮子）
  const api = read(new URL('../src/lib/api.ts', import.meta.url));
  ok(/dramaInspect: \(epId: string, variant\?: 'full' \| 'storyboard'\) =>/.test(api), 'api 要有 dramaInspect');
  ok(/\/inspect\$\{/.test(api) && /method: 'POST'/.test(api), '走 POST /inspect');
  ok(/const r = await api\.dramaInspect\(epId\);/.test(src), '按钮点击调用 dramaInspect');
  ok(/setInspection\(r\)/.test(src), '核验后刷新视图');
  // 如实说明：重新核验不生成报告
  ok(/REINSPECT_HINT/.test(src), '要提示「重新核验不生成报告」');
  ok(REINSPECT_HINT.includes('不会生成质检报告'), REINSPECT_HINT);
  ok(/NO_REINSPECT_API_TEXT/.test(src), '仍不放行时给「联系维护」的出路');
  ok(REINSPECT_LABEL === '重新核验');
});

test('R17：下载闸门与后端同源（inspection），不再用旧 qa-report 当依据', () => {
  const src = read(PAGE);
  ok(/api\.dramaInspection\(epId\)/.test(src), '页面拉 inspection');
  ok(/inspectionView\(inspection\)/.test(src), '视图来自 inspection');
  ok(!/qcStatusOfReport\(/.test(src), '页面不再用 qa-report 推导闸门');
  ok(!/api\.dramaQaReport\(/.test(src), '页面不再调 qa-report');
  ok(/const qcBlocked = !view\.canDownload;/.test(src), '闸门看 canDownload');
  // 禁用原因也带「为什么 / 怎么办」
  ok(/为什么重要：\{view\.status === 'blocked'/.test(src), '禁用原因区也要说为什么');
  ok(/怎么办：逐项补齐后点上方/.test(src), '禁用原因区要说怎么办');
});
