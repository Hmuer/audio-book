/**
 * 消费式授权留痕（W316）· 纯逻辑。
 *
 * 规格：docs/drama-quality/authorization-spec-20261217.md（2026-12-18 版）
 * 一句话：花钱 / 绕过闸门的动作，必须在同一次操作里带「原因类型 + 具体理由」。
 *
 * 三条不能松的口径：
 * 1. 前端校验只是体验，后端仍会用同一套规则再验一次（422 `AUTH_*`）。
 * 2. 不预填、不记忆、不默认「其他」；每次动作重新问。
 * 3. 一次操作只问一次（批量操作在同一个弹窗里确认）。
 */

/** 需要授权留痕的动作（规格 §1；`project_unfreeze` 是工单追加的「解除项目冻结」） */
export type AuthActionId =
  | 'project_unfreeze'
  | 'qa_unblock'
  | 'budget_unblock'
  | 'budget_raise'
  | 'cost_override'
  | 'manual_rerun_image'
  | 'manual_rerun_video'
  | 'manual_rerun_audio'
  | 'manual_rerun_episode';

export type ReasonCode =
  | 'content_reviewed'
  | 'cost_budget_adjusted'
  | 'failure_retry'
  | 'quality_redo'
  | 'price_unknown_accepted'
  | 'creative_decision'
  | 'other';

/** 原因类型（规格 §2，单选，默认空） */
export const REASON_CODES: Array<{ code: ReasonCode; label: string }> = [
  { code: 'content_reviewed', label: '内容已人工核对' },
  { code: 'cost_budget_adjusted', label: '成本/预算调整' },
  { code: 'failure_retry', label: '故障重试' },
  { code: 'quality_redo', label: '质量不达标重做' },
  { code: 'price_unknown_accepted', label: '单价未知，接受估算' },
  { code: 'creative_decision', label: '人工创作判断' },
  { code: 'other', label: '其他' },
];

const REASON_LABEL: Record<string, string> = Object.fromEntries(REASON_CODES.map(r => [r.code, r.label]));

/** 每个动作允许的原因类型（规格 §2 表格；后端不允的 code 会 422 AUTH_REASON_CODE_NOT_ALLOWED） */
export const ACTION_META: Record<AuthActionId, {
  label: string;
  codes: ReasonCode[];
  placeholder: string;
}> = {
  project_unfreeze: {
    label: '解除项目冻结',
    codes: ['content_reviewed', 'failure_retry', 'cost_budget_adjusted', 'other'],
    placeholder: '例如：已核对冻结原因，确认恢复生成',
  },
  qa_unblock: {
    label: '放行质检阻断',
    codes: ['content_reviewed', 'quality_redo', 'creative_decision', 'other'],
    placeholder: '例如：已看片确认质检误判，需要放行',
  },
  budget_unblock: {
    label: '解除预算阻断',
    codes: ['cost_budget_adjusted', 'failure_retry', 'other'],
    placeholder: '例如：预算已调整，确认继续生成',
  },
  budget_raise: {
    label: '调高预算/额度',
    codes: ['cost_budget_adjusted', 'other'],
    placeholder: '例如：本集还需再出一版，预算不足',
  },
  cost_override: {
    label: '按未知单价放行',
    codes: ['price_unknown_accepted', 'cost_budget_adjusted', 'other'],
    placeholder: '例如：单价未知，本次接受估算',
  },
  manual_rerun_image: {
    label: '人工重跑出图',
    codes: ['quality_redo', 'failure_retry', 'creative_decision', 'other'],
    placeholder: '例如：质量不达标重做，换一版',
  },
  manual_rerun_video: {
    label: '人工重跑出片',
    codes: ['quality_redo', 'failure_retry', 'creative_decision', 'other'],
    placeholder: '例如：画面不合格重做，换一版',
  },
  manual_rerun_audio: {
    label: '人工重跑配音',
    codes: ['quality_redo', 'failure_retry', 'creative_decision', 'other'],
    placeholder: '例如：配音不合角色，重新配一版',
  },
  manual_rerun_episode: {
    label: '人工重跑整集',
    codes: ['quality_redo', 'failure_retry', 'creative_decision', 'other'],
    placeholder: '例如：本集质量不达标，整集重跑',
  },
};

/** 弹窗请求：页面先收集理由，payload 再由 run 发到后端 */
export interface AuthRequest {
  action: AuthActionId;
  title: string;
  consequence?: string;
  target?: string;
  confirmText?: string;
  danger?: boolean;
  run: (payload: { reason_code: string; reason_text: string }) => Promise<any>;
}

export const AUTH_REASON_MAX = 200;
export const AUTH_REASON_MIN = 4;

export interface ReasonCheck {
  ok: boolean;
  /** 第一个没通过的原因（中文，直接显示在按钮下方） */
  error: string;
}

/** 敏感信息模式（规格 §3.1；命中即拒，不回显命中片段） */
const SENSITIVE_PATTERNS: RegExp[] = [
  /sk-[A-Za-z0-9_-]{12,}/,
  /ghp_[A-Za-z0-9]{20,}/,
  /AKIA[0-9A-Z]{16}/,
  /Bearer\s+[A-Za-z0-9._-]{16,}/,
  /eyJ[A-Za-z0-9_-]{20,}/,
  /(password|passwd|secret|token|api[_-]?key|access[_-]?key|webhook)\s*[:=：]\s*\S{4,}/i,
  /[A-Za-z0-9+/=_-]{32,}/,
  /https?:\/\/\S+/,
  /(¥|￥|RMB|CNY|USD|\$)\s*\d/,
  /\d+(\.\d+)?\s*(元|块|积分|credits?)/i,
  // 后端 normalize_reason 同样按关键词拦：凭据 / 密钥 / 价格 / credential / api_key
  /凭据|密钥|价格|credential|api[_-]?key|secret|token|password/i,
];

/**
 * 低信息理由：不足 2 个汉字（后端 `normalize_reason` 硬要求「至少包含 2 个汉字」，
 * 纯英文/纯数字都会被 422，所以前端不再放行「3 个连续字母」）。
 */
export function isLowInfoReason(text: string): boolean {
  return (text.match(/[\u4e00-\u9fa5]/g) || []).length < 2;
}

export function hasSensitiveReason(text: string): boolean {
  return SENSITIVE_PATTERNS.some(re => re.test(text));
}

/** 前端校验（与后端规则同一套；后端仍是唯一可信校验） */
export function validateReason(action: AuthActionId, code: string, raw: string): ReasonCheck {
  const meta = ACTION_META[action];
  if (!meta) return { ok: false, error: '未知动作，不能提交' };
  const c = String(code || '').trim();
  if (!c) return { ok: false, error: '请选择原因类型' };
  if (!meta.codes.includes(c as ReasonCode)) return { ok: false, error: '该动作不支持这个原因类型' };
  const text = String(raw ?? '');
  const trimmed = text.trim();
  if (!trimmed) return { ok: false, error: '请填写理由' };
  if (trimmed.length < AUTH_REASON_MIN) return { ok: false, error: `理由至少 ${AUTH_REASON_MIN} 个字` };
  if (trimmed.length > AUTH_REASON_MAX) return { ok: false, error: `理由最多 ${AUTH_REASON_MAX} 字` };
  if (/[\r\n]/.test(trimmed)) return { ok: false, error: '理由请写单行（不要换行）' };
  if (isLowInfoReason(trimmed)) return { ok: false, error: '请写清为什么放行：理由至少包含 2 个汉字' };
  if (hasSensitiveReason(trimmed)) return { ok: false, error: '理由里不要包含凭据、密钥、链接或价格' };
  return { ok: true, error: '' };
}

/**
 * 请求体：规格字段是 `reason_code` + `reason_text`。
 * 工单里写作 `reason`——后端定稿若是 `reason`，只改这一个常量。
 */
export const AUTH_REASON_FIELD = 'reason_text';

export function reasonPayload(code: string, raw: string): Record<string, string> {
  return { reason_code: String(code || '').trim(), [AUTH_REASON_FIELD]: String(raw ?? '').trim() };
}

/** 后端错误码 → 中文（同时认规格的 AUTH_* 与工单的 AUTHORIZATION_REASON_*） */
const AUTH_ERROR_TEXT: Record<string, string> = {
  AUTH_REASON_REQUIRED: '请选择原因类型并填写理由',
  AUTHORIZATION_REASON_REQUIRED: '请选择原因类型并填写理由',
  AUTH_REASON_TOO_SHORT: `理由太短（至少 ${AUTH_REASON_MIN} 个字）`,
  AUTH_REASON_TOO_LONG: `理由太长（最多 ${AUTH_REASON_MAX} 字）`,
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

/** 授权类错误码集合（是否要就地重开/保留弹窗的依据） */
export const AUTH_ERROR_CODES = new Set(Object.keys(AUTH_ERROR_TEXT));

/** 从错误体里取 code：detail 可能是字符串，也可能是 {code,message} */
export function authErrorCode(body: unknown): string {
  const detail = (body as any)?.detail;
  if (typeof detail === 'string') {
    const m = detail.match(/^([A-Z][A-Z0-9_]{3,})/);
    return m ? m[1] : '';
  }
  if (detail && typeof detail === 'object' && typeof (detail as any).code === 'string') {
    return String((detail as any).code);
  }
  if (typeof (body as any)?.code === 'string') return String((body as any).code);
  return '';
}

/** 422/403 兜底文案：认得的 code 翻中文，认不得的原样带出（不吞掉真实原因） */
export function authErrorText(status: number, body: unknown, fallback = ''): string {
  const code = authErrorCode(body);
  if (code && AUTH_ERROR_TEXT[code]) return `${AUTH_ERROR_TEXT[code]}（${code}）`;
  if (code) return `${fallback || '操作被拒绝'}（${code}）`;
  if (status === 401) return AUTH_ERROR_TEXT.AUTH_UNAUTHORIZED;
  if (status === 403) return AUTH_ERROR_TEXT.AUTH_FORBIDDEN;
  const detail = (body as any)?.detail;
  const msg = typeof detail === 'string' ? detail : fallback;
  return msg || `请求失败（HTTP ${status}）`;
}

export const AUTH_LIST_TITLE = '人工操作记录';
/** 审计接口未上线时的占位（不编数据） */
export const AUTH_LIST_NOT_READY = '接口未就绪：授权记录暂不可查（不影响上面的操作与理由校验）';
export const AUTH_LIST_EMPTY = '还没有授权记录';
export const AUTH_UNATTRIBUTED = '历史操作，未归属';

export interface AuthorizationRow {
  id: string;
  time: string;
  actionLabel: string;
  actor: string;
  reasonLabel: string;
  reasonText: string;
  summary: string;
  unattributed: boolean;
}

/** 审计接口一行 → 界面行；标签优先用后端给的 action_label / reason_label，不硬编中文 */
export function authorizationRow(item: any, fallbackLabel = '未知动作'): AuthorizationRow {
  const id = String(item?.id ?? '');
  const time = String(item?.created_at ?? '');
  const unattributed = String(item?.actor_kind ?? '') === 'unattributed';
  const reasonText = String(item?.reason_text ?? '');
  return {
    id,
    time,
    actionLabel: String(item?.action_label || item?.action || fallbackLabel),
    actor: unattributed ? AUTH_UNATTRIBUTED : String(item?.actor_username || '—'),
    reasonLabel: String(item?.reason_label || REASON_LABEL[String(item?.reason_code ?? '')] || item?.reason_code || '—'),
    reasonText,
    summary: reasonText.length > 40 ? `${reasonText.slice(0, 40)}…` : reasonText,
    unattributed,
  };
}

/** 审计接口 404/501 → 「接口未就绪」；其余错误如实显示 */
export function authListErrorText(status: number | undefined, message: string): string {
  if (status === 404 || status === 501) return AUTH_LIST_NOT_READY;
  return message ? `授权记录读取失败：${message}` : '授权记录读取失败';
}