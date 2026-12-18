/**
 * W316 授权留痕（前端）· 纯逻辑回归。
 * 纯 node：`node --test tests/drama-auth.test.mjs`
 * 逻辑与 frontend/src/lib/dramaAuth.ts 同源（内联镜像 + 源码层断言，防镜像偏离）。
 *
 * 规格：docs/drama-quality/authorization-spec-20261217.md
 */
import { deepStrictEqual, ok, strictEqual } from 'node:assert';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

const AUTH = new URL('../src/lib/dramaAuth.ts', import.meta.url);
const DIALOG = new URL('../src/components/DramaAuthorizationDialog.tsx', import.meta.url);
const PAGE = new URL('../src/components/DramaWorkbenchPage.tsx', import.meta.url);
const API = new URL('../src/lib/api.ts', import.meta.url);
const CAND = new URL('../src/components/DramaShotCandidates.tsx', import.meta.url);
const read = u => readFileSync(u, 'utf8');

// ---------------- 镜像：枚举与校验 ----------------
const REASON_CODES = [
  ['content_reviewed', '内容已人工核对'],
  ['cost_budget_adjusted', '成本/预算调整'],
  ['failure_retry', '故障重试'],
  ['quality_redo', '质量不达标重做'],
  ['price_unknown_accepted', '单价未知，接受估算'],
  ['creative_decision', '人工创作判断'],
  ['other', '其他'],
];
const ACTION_CODES = {
  project_unfreeze: ['content_reviewed', 'failure_retry', 'cost_budget_adjusted', 'other'],
  qa_unblock: ['content_reviewed', 'quality_redo', 'creative_decision', 'other'],
  budget_unblock: ['cost_budget_adjusted', 'failure_retry', 'other'],
  budget_raise: ['cost_budget_adjusted', 'other'],
  cost_override: ['price_unknown_accepted', 'cost_budget_adjusted', 'other'],
  manual_rerun_image: ['quality_redo', 'failure_retry', 'creative_decision', 'other'],
  manual_rerun_video: ['quality_redo', 'failure_retry', 'creative_decision', 'other'],
  manual_rerun_audio: ['quality_redo', 'failure_retry', 'creative_decision', 'other'],
  manual_rerun_episode: ['quality_redo', 'failure_retry', 'creative_decision', 'other'],
};
const MAX = 200;
const MIN = 4;

const SENSITIVE = [
  /sk-[A-Za-z0-9_-]{12,}/, /ghp_[A-Za-z0-9]{20,}/, /AKIA[0-9A-Z]{16}/,
  /Bearer\s+[A-Za-z0-9._-]{16,}/, /eyJ[A-Za-z0-9_-]{20,}/,
  /(password|passwd|secret|token|api[_-]?key|access[_-]?key|webhook)\s*[:=：]\s*\S{4,}/i,
  /[A-Za-z0-9+/=_-]{32,}/, /https?:\/\/\S+/,
  /(¥|￥|RMB|CNY|USD|\$)\s*\d/, /\d+(\.\d+)?\s*(元|块|积分|credits?)/i,
  /凭据|密钥|价格|credential|api[_-]?key|secret|token|password/i,
];
function isLowInfoReason(text) {
  // 后端 normalize_reason：理由必须含 ≥2 个汉字（纯英文也会 422）
  return (text.match(/[\u4e00-\u9fa5]/g) || []).length < 2;
}
function hasSensitiveReason(text) { return SENSITIVE.some(re => re.test(text)); }
function validateReason(action, code, raw) {
  const codes = ACTION_CODES[action];
  if (!codes) return { ok: false, error: '未知动作，不能提交' };
  const c = String(code || '').trim();
  if (!c) return { ok: false, error: '请选择原因类型' };
  if (!codes.includes(c)) return { ok: false, error: '该动作不支持这个原因类型' };
  const trimmed = String(raw ?? '').trim();
  if (!trimmed) return { ok: false, error: '请填写理由' };
  if (trimmed.length < MIN) return { ok: false, error: `理由至少 ${MIN} 个字` };
  if (trimmed.length > MAX) return { ok: false, error: `理由最多 ${MAX} 字` };
  if (/[\r\n]/.test(trimmed)) return { ok: false, error: '理由请写单行（不要换行）' };
  if (isLowInfoReason(trimmed)) return { ok: false, error: '请写清为什么放行：理由至少包含 2 个汉字' };
  if (hasSensitiveReason(trimmed)) return { ok: false, error: '理由里不要包含凭据、密钥、链接或价格' };
  return { ok: true, error: '' };
}
const AUTH_ERROR_TEXT = {
  AUTH_REASON_REQUIRED: '请选择原因类型并填写理由',
  AUTHORIZATION_REASON_REQUIRED: '请选择原因类型并填写理由',
  AUTH_REASON_TOO_SHORT: `理由太短（至少 ${MIN} 个字）`,
  AUTH_REASON_TOO_LONG: `理由太长（最多 ${MAX} 字）`,
  AUTH_REASON_LOW_INFO: '理由太空泛，请写清楚原因',
  AUTH_REASON_MULTILINE: '理由请写单行（不要换行）',
  AUTH_REASON_SENSITIVE: '理由里不要包含密钥、链接或价格数字',
  AUTH_REASON_CODE_NOT_ALLOWED: '该动作不支持这个原因类型',
  AUTHORIZATION_REASON_INVALID: '理由不合法，请重填',
  AUTHORIZATION_REASON_TOO_LONG: '理由太长（最多 200 字）',
  AUTHORIZATION_REASON_SENSITIVE: '理由里不要包含凭据、密钥、链接或价格',
  AUTHORIZATION_CODE_REQUIRED: '缺少原因类型',
  AUTHORIZATION_CODE_INVALID: '原因类型不合法',
  AUTHORIZATION_INVALID: '理由不合法，请重填',
  AUTH_FORBIDDEN: '没有权限执行该操作（仅项目所有者或管理员）',
  AUTH_UNAUTHORIZED: '登录已失效，请重新登录',
};
function authErrorCode(body) {
  const detail = body?.detail;
  if (typeof detail === 'string') {
    const m = detail.match(/^([A-Z][A-Z0-9_]{3,})/);
    return m ? m[1] : '';
  }
  if (detail && typeof detail === 'object' && typeof detail.code === 'string') return detail.code;
  if (typeof body?.code === 'string') return body.code;
  return '';
}
function authErrorText(status, body, fallback = '') {
  const code = authErrorCode(body);
  if (code && AUTH_ERROR_TEXT[code]) return `${AUTH_ERROR_TEXT[code]}（${code}）`;
  if (code) return `${fallback || '操作被拒绝'}（${code}）`;
  if (status === 401) return AUTH_ERROR_TEXT.AUTH_UNAUTHORIZED;
  if (status === 403) return AUTH_ERROR_TEXT.AUTH_FORBIDDEN;
  const detail = body?.detail;
  const msg = typeof detail === 'string' ? detail : fallback;
  return msg || `请求失败（HTTP ${status}）`;
}
function reasonPayload(code, raw) {
  return { reason_code: String(code || '').trim(), reason_text: String(raw ?? '').trim() };
}
function authorizationRow(item) {
  const unattributed = String(item?.actor_kind ?? '') === 'unattributed';
  const reasonText = String(item?.reason_text ?? '');
  const label = (REASON_CODES.find(([c]) => c === item?.reason_code) || [])[1];
  return {
    actionLabel: String(item?.action_label || item?.action || '未知动作'),
    actor: unattributed ? '历史操作，未归属' : String(item?.actor_username || '—'),
    summary: reasonText.length > 40 ? `${reasonText.slice(0, 40)}…` : reasonText,
    unattributed,
    reasonLabel: String(item?.reason_label || label || item?.reason_code || '—'),
  };
}

// ================= 1. 哪些动作必须问理由（工单四类 + 规格九项） =================
test('W316：四类付费/放行动作都走 askAuth，不再用无理由的确认框直接执行', () => {
  const page = read(PAGE);
  // 解除项目冻结
  ok(/action: 'project_unfreeze'/.test(page), '解冻项目必须带理由');
  ok(/api\.dramaUnfreeze\(id, payload\)/.test(page), '解冻请求带授权体');
  // 解除熔断
  ok(/action: 'budget_unblock'/.test(page), '解除熔断必须带理由');
  ok(/api\.dramaUnblock\(id, payload\)/.test(page), '解除熔断请求带授权体');
  // 单镜出图 / 出片 / 配音
  ok(/kind === 'image'[\s\S]{0,80}'manual_rerun_image'/.test(page), '单镜出图 → manual_rerun_image');
  ok(/kind === 'video' \? 'manual_rerun_video'/.test(page), '单镜出片 → manual_rerun_video');
  ok(/'manual_rerun_audio'/.test(page), '单镜配音 → manual_rerun_audio');
  // 整集重跑
  ok(/action: 'manual_rerun_episode'/.test(page), '整集重跑必须带理由');
  ok(/stageIsPaidRerun/.test(page), '阶段重跑要能判定');
  ok(/runStageWithAuth\(stage\)/.test(page) && /runStageWithAuth\(primaryStage\)/.test(page),
    '桌面与移动端阶段按钮都走守卫');
  // 定妆图 / 场景图（付费出图）
  ok(/api\.dramaRegenAssetImage\((a|modalAsset)\.id, payload\)/.test(page), '资产重出图带授权体');
  ok(/api\.dramaRegenAssetImage\(asset\.id, payload\)/.test(page), '单张出图带授权体');
});

test('W316：视频阶段「已有产物再提交」才问整集重跑；compose 与项目级 outline 不在此列', () => {
  const page = read(PAGE);
  const fn = page.slice(page.indexOf('const stageIsPaidRerun'), page.indexOf('const runStageWithAuth'));
  ok(/isProjectStage\(stage\)/.test(fn), '项目级阶段排除');
  ok(/stage === 'compose'/.test(fn), '合成是免费动作，不该弹理由');
  ok(/stageReachedIndex\(epStatus, true\) > i/.test(fn), '已完成该阶段才算重跑');
});

test('W316：免费的「重新核验」不弹理由', () => {
  const page = read(PAGE);
  const i = page.indexOf('const doReinspect');
  ok(i > 0, '重新核验存在');
  const seg = page.slice(i, i + 900);
  ok(!/askAuth/.test(seg), '重新核验不需要授权理由');
});

// ================= 2. 原因类型与动作的对应关系 =================
test('W316：每个动作只给允许的原因类型；不匹配的 code 被拦', () => {
  for (const [action, codes] of Object.entries(ACTION_CODES)) {
    for (const [code] of REASON_CODES) {
      const r = validateReason(action, code, '人工核对后确认继续');
      strictEqual(r.ok, codes.includes(code), `${action} + ${code}`);
    }
  }
  // 典型：出图不能用「单价未知」
  strictEqual(validateReason('manual_rerun_image', 'price_unknown_accepted', '质量不达标重做').ok, false);
  // 典型：cost_override 只接受单价相关
  strictEqual(validateReason('cost_override', 'price_unknown_accepted', '单价未知，接受估算').ok, true);
  // 原因类型默认空 → 拦
  strictEqual(validateReason('project_unfreeze', '', '人工核对后确认继续').error, '请选择原因类型');
});

// ================= 3. 理由文本校验 =================
test('W316：理由不许空 / 纯空格 / 纯数字 / 纯符号 / 换行 / 敏感信息', () => {
  const A = 'manual_rerun_image';
  strictEqual(validateReason(A, 'quality_redo', '').error, '请填写理由');
  strictEqual(validateReason(A, 'quality_redo', '     ').error, '请填写理由');
  strictEqual(validateReason(A, 'quality_redo', '123456').error, '请写清为什么放行：理由至少包含 2 个汉字');
  strictEqual(validateReason(A, 'quality_redo', '。。。。。').error, '请写清为什么放行：理由至少包含 2 个汉字');
  strictEqual(validateReason(A, 'quality_redo', '重做').error, '理由至少 4 个字');
  strictEqual(validateReason(A, 'quality_redo', '好'.repeat(201)).error, '理由最多 200 字');
  strictEqual(validateReason(A, 'quality_redo', '第一行\n第二行').error, '理由请写单行（不要换行）');
  // 敏感：密钥 / URL / 价格
  strictEqual(validateReason(A, 'quality_redo', '质量不达标 sk-abcdefghijklmn').error, '理由里不要包含凭据、密钥、链接或价格');
  strictEqual(validateReason(A, 'quality_redo', '看 https://example.com/x 不合格').error, '理由里不要包含凭据、密钥、链接或价格');
  strictEqual(validateReason(A, 'quality_redo', '一张 0.57元/张 太贵').error, '理由里不要包含凭据、密钥、链接或价格');
  strictEqual(validateReason(A, 'quality_redo', '单价 1234 元太贵').error, '理由里不要包含凭据、密钥、链接或价格');
  // 合法：≥2 个汉字（纯英文按后端会被 422，前端不再放行）
  strictEqual(validateReason(A, 'quality_redo', '质量不达标重做').ok, true);
  strictEqual(validateReason(A, 'quality_redo', 'retry ok').ok, false);
  strictEqual(validateReason(A, 'quality_redo', '重试一次').ok, true);
  // 边界：4 个字刚好、200 字刚好
  strictEqual(validateReason(A, 'quality_redo', '重新出图').ok, true);
  strictEqual(validateReason(A, 'quality_redo', '质'.repeat(200)).ok, true);
  ok(isLowInfoReason('abc') === true, '纯英文不足 2 个汉字 → 低信息（后端同样拒绝）');
  ok(isLowInfoReason('a1b2') === true, '字母数字混杂仍是低信息');
  ok(isLowInfoReason('重试') === false, '2 个汉字刚好通过');
  ok(hasSensitiveReason('Bearer abcdefghijklmnop') === true);
  ok(hasSensitiveReason('已看片确认质检误判') === false);
});

// ================= 4. 422 / 401 / 403 兜底 =================
test('W316：422 缺理由 → 就地中文提示（同时认工单与规格两套 code）', () => {
  const spec = authErrorText(422, { detail: { code: 'AUTH_REASON_REQUIRED', message: 'reason required' } });
  const order = authErrorText(422, { detail: 'AUTHORIZATION_REASON_REQUIRED: reason is required' });
  ok(spec.includes('请选择原因类型并填写理由'), spec);
  ok(order.includes('请选择原因类型并填写理由'), order);
  ok(authErrorText(422, { detail: 'AUTH_REASON_SENSITIVE' }).includes('不要包含密钥'));
  ok(authErrorText(422, { detail: 'AUTHORIZATION_REASON_INVALID' }).includes('理由不合法'));
  // 认不得的 code：原样带出，不吞
  ok(authErrorText(422, { detail: 'WEIRD_CODE' }, '提交失败').includes('WEIRD_CODE'));
  // 403 / 401
  ok(authErrorText(403, { detail: { code: 'AUTH_FORBIDDEN' } }).includes('没有权限'));
  ok(authErrorText(403, null).includes('没有权限'));
  ok(authErrorText(401, null).includes('登录已失效'));
  // 兜底：没有 code 也没有 detail
  ok(authErrorText(500, null, '炸了').includes('炸了'));
});

test('W316：弹窗失败不关闭、不丢输入（源码契约）', () => {
  const dialog = read(DIALOG);
  const page = read(PAGE);
  // 失败只 setAuthError，不 setAuthReq(null)
  const submit = page.slice(page.indexOf('const submitAuth'), page.indexOf('const loadAuthList'));
  ok(/setAuthReq\(null\)/.test(submit), '成功路径要关闭');
  const catchSeg = submit.slice(submit.indexOf('catch'));
  ok(/setAuthError\(/.test(catchSeg), '失败路径写错误');
  ok(!/setAuthReq\(null\)/.test(catchSeg), '失败路径不许关闭弹窗');
  ok(/serverError/.test(dialog), '弹窗显示服务端错误');
  // 提交中禁用
  ok(/disabled=\{!check\.ok \|\| submitting\}/.test(dialog), '未通过校验或提交中 → 按钮禁用');
  // 弹窗打开即清空：不预填、不记住上次
  ok(/setCode\(''\); setText\(''\); setTouched\(false\)/.test(dialog), '每次打开都是空的');
  // 理由不进 localStorage
  ok(!/localStorage/.test(dialog), '弹窗不写 localStorage');
  ok(!/localStorage/.test(read(AUTH)), '校验逻辑不碰 localStorage');
});

test('W316：一次操作只问一次（批量不做逐项弹窗）', () => {
  const page = read(PAGE);
  // askAuth 只在一个地方被调用链触发；没有循环里 askAuth
  const loops = page.match(/for\s*\([^)]*\)\s*\{[^}]{0,400}askAuth\(/g) || [];
  strictEqual(loops.length, 0, '循环里不能弹授权框');
  strictEqual((page.match(/<DramaAuthorizationDialog/g) || []).length, 1, '页面只挂一个授权弹窗');
});

// ================= 5. 请求体字段 =================
test('W316：请求体是 reason_code + reason_text（规格字段，不塞进 GET）', () => {
  deepStrictEqual(reasonPayload('quality_redo', ' 质量不达标重做 '), {
    reason_code: 'quality_redo', reason_text: '质量不达标重做',
  });
  const api = read(API);
  ok(/dramaUnfreeze: \(id: string, auth\?: Record<string, string>\)/.test(api), '解冻带 auth');
  ok(/dramaUnblock: \(id: string, auth\?: Record<string, string>\)/.test(api), '解除熔断带 auth');
  ok(/dramaRegenShotImage: \(shotId: number, auth\?: Record<string, string>\)/.test(api), '单镜出图带 auth');
  ok(/dramaStage: \(id: string, stage: DramaStage, episodeId\?: string,/.test(api), '阶段接口带 auth 选项');
  ok(/opts\?\.auth/.test(api), '阶段请求体合并授权字段');
  // 审计列表：只读 GET
  ok(/dramaAuthorizations: \(projectId: string, pageSize = 5\)/.test(api), '审计列表接口');
  ok(/\/api\/drama\/authorizations\?project_id=/.test(api), '审计接口路径');
});

// ================= 6. 审计列表（接口未就绪 → 明说，不编数据） =================
test('W316：审计行标签来自后端；无人归属标「历史操作，未归属」', () => {
  const r = authorizationRow({
    id: 7, created_at: '2026-12-18T01:23:00Z', action: 'manual_rerun_image',
    action_label: '人工重跑出图', reason_code: 'quality_redo', reason_label: '质量不达标重做',
    reason_text: '质量不达标，换一版画面', actor_username: 'admin', actor_kind: 'user',
  });
  strictEqual(r.actionLabel, '人工重跑出图');
  strictEqual(r.reasonLabel, '质量不达标重做');
  strictEqual(r.actor, 'admin');
  strictEqual(r.summary, '质量不达标，换一版画面');
  // 后端没给 label → 本地兜底翻中文
  const r2 = authorizationRow({ id: 8, action: 'budget_unblock', reason_code: 'cost_budget_adjusted', reason_text: 'x', actor_kind: 'unattributed' });
  strictEqual(r2.reasonLabel, '成本/预算调整');
  strictEqual(r2.actor, '历史操作，未归属');
  strictEqual(r2.unattributed, true);
  // 长理由截断 40 字
  const long = '很长的理由'.repeat(20);
  strictEqual(authorizationRow({ reason_text: long }).summary.length, 41);
  // 空理由
  strictEqual(authorizationRow({}).summary, '');
});

test('W316：审计接口 404/501 显示「接口未就绪」，不显示空列表冒充', () => {
  const notReady = '接口未就绪：授权记录暂不可查（不影响上面的操作与理由校验）';
  const page = read(PAGE);
  ok(/notReady/.test(page), '页面有「未就绪」态');
  ok(/404 \|\| status === 501/.test(page), '404/501 才判未就绪');
  ok(read(AUTH).includes(notReady), '文案在 lib 里定死');
  // 页面把 notReady 渲染成 warn 色，而不是「还没有授权记录」
  ok(/authList\.notReady \?/.test(page), '未就绪单独分支');
});
// ================= 7. R19：候选页放行共用同一弹窗 + 解冻必须弹窗 =================
test('R19：候选页放行走同一个授权弹窗（qa_unblock），不再自带确认框', () => {
  const cand = read(CAND);
  // 复用共享类型与弹窗（由页面传入 askAuth，页面只挂一个 DramaAuthorizationDialog）
  ok(/import type \{ AuthRequest \} from '@\/lib\/dramaAuth'/.test(cand), '复用 lib 的 AuthRequest 类型');
  ok(/askAuth: \(req: AuthRequest\) => void/.test(cand), '组件接收共享弹窗');
  ok(/action: 'qa_unblock'/.test(cand), '动作名 qa_unblock');
  ok(/run: payload => runUnblock\(scope, payload\)/.test(cand), '理由通过弹窗 payload 传入');
  // 旧的「可选放行原因」输入框必须消失（它是不带 reason_code 的旁路）
  ok(!/放行原因（可选）/.test(cand), '旧的可选理由输入框已移除');
  ok(!/setConfirm\(/.test(cand), '不再用组件内确认框');
  // 放行请求带授权体
  ok(/api\.dramaUnblockShot\(shotId, payload\)/.test(cand), '单镜放行带 payload');
  ok(/api\.dramaUnblockShot\(id, payload\)/.test(cand), '整集逐镜放行也带 payload');
  // 页面把 askAuth 传给候选面板（同一个实例，不是第二个弹窗组件）
  const page = read(PAGE);
  ok(/<DramaShotCandidates[\s\S]{0,600}askAuth=\{askAuth\}/.test(page), '页面把 askAuth 传下去');
});

test('R19：放行接口必须收 reason_code + reason_text（不能只发 reason）', () => {
  const api = read(API);
  ok(/dramaUnblockShot: \(shotId: number, auth\?: \{ reason_code: string; reason_text: string \}\)/.test(api),
    '签名要求 reason_code + reason_text');
  ok(!/dramaUnblockShot[\s\S]{0,200}\{ reason \}/.test(api), '不再只发 { reason }');
  const cand = read(CAND);
  ok(/reason_code: string; reason_text: string/.test(cand), 'payload 形状一致');
});

test('R19：解冻只有弹窗一条路，动作名 project_unfreeze', () => {
  const page = read(PAGE);
  // 全仓只有一处调用解冻，且在授权弹窗的 run 里
  const calls = [...page.matchAll(/api\.dramaUnfreeze\(([^)]*)\)/g)].map(m => m[1]);
  ok(calls.length === 1, `解冻调用只应有 1 处，实际 ${calls.length}`);
  ok(/id, payload/.test(calls[0]), '解冻请求带授权 payload');
  ok(/action: 'project_unfreeze'/.test(page), '动作名 project_unfreeze');
  // 解冻按钮本身只负责打开弹窗，不能直连接口
  const btn = page.slice(page.indexOf('>解冻</button>') - 700, page.indexOf('>解冻</button>'));
  ok(/askAuth\(\{/.test(btn), '解冻按钮 → 弹窗');
  ok(/run: async payload =>/.test(btn), '真正请求在 run 里');
  ok(!/onClick=\{async[\s\S]{0,80}dramaUnfreeze/.test(page), '没有「点一下就解冻」的旁路');
});
