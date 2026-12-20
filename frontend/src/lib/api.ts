// Thin fetch wrappers. In static export mode we call backend same origin (/api).

import type { DemandMapResp } from './demandMap';
import type { NamingGenerateReq, NamingGenerateResp, NamingKindsResp } from './naming';
import type { NamingLedgerPutResp, NamingLedgerResp } from './placeholder';
import type { DramaNameCandidatesResp, DramaNamesResp } from './dramaNames';
import type { NovelNameCandidatesResp, NovelNamesResp } from './novelNames';

const BASE = '';
const TOKEN_KEY = 'novel_tts_token';
const TOKEN_EXP_KEY = 'novel_tts_token_exp';

// ---------- Token 管理 ----------

export function getToken(): string | null {
  if (typeof window === 'undefined') return null;
  const token = localStorage.getItem(TOKEN_KEY);
  if (!token) return null;
  // 过期检查（前端兜底；后端 JWT exp 才是权威）
  const exp = localStorage.getItem(TOKEN_EXP_KEY);
  if (exp) {
    const expMs = parseInt(exp, 10);
    if (Date.now() > expMs) {
      // 已过期，清掉
      localStorage.removeItem(TOKEN_KEY);
      localStorage.removeItem(TOKEN_EXP_KEY);
      return null;
    }
  }
  return token;
}

export function setToken(token: string, expiresAtIso: string): void {
  if (typeof window === 'undefined') return;
  localStorage.setItem(TOKEN_KEY, token);
  // 后端 isoformat() 不带时区后缀，必须按 UTC 解析，否则 Asia/Shanghai 差 +8h
  // 会让 JWT 过期检查提前 8 小时误判
  const iso = expiresAtIso.replace(' ', 'T');
  const hasTz = /Z|[+-]\d{2}:?\d{2}$/.test(iso);
  const expMs = new Date(hasTz ? iso : iso + 'Z').getTime();
  if (!Number.isNaN(expMs)) {
    localStorage.setItem(TOKEN_EXP_KEY, String(expMs));
  }
}

export function clearToken(): void {
  if (typeof window === 'undefined') return;
  localStorage.removeItem(TOKEN_KEY);
  localStorage.removeItem(TOKEN_EXP_KEY);
}

export function isLoggedIn(): boolean {
  return getToken() !== null;
}

// 401 时自动跳登录页
let _onAuthFail: (() => void) | null = null;
export function setOnAuthFail(cb: () => void): void {
  _onAuthFail = cb;
}

/**
 * 把任意 caught value 转成 console.error 友好的可打印结构。
 * 直接 console.error('prefix:', err) 在某些工具/日志序列化时会写成 'prefix: {}'，
 * 因为 Error 实例的 message/stack 属性不可枚举，JSON.stringify(new Error('x')) === '{}'。
 */
export function errToLog(e: unknown): { message: string; name?: string; cause?: unknown } | unknown {
  if (e instanceof Error) {
    return {
      name: e.name,
      message: e.message,
      cause:
        e.cause instanceof Error
          ? { name: e.cause.name, message: e.cause.message }
          : (e.cause as unknown) ?? undefined,
    };
  }
  return e;
}

/** 项目冻结监听：任何请求意外返回 PROJECT_FROZEN 时立刻通知界面（不等本地状态刷新） */
let _onFrozen: ((reason: string) => void) | null = null;
export function setFrozenListener(fn: ((reason: string) => void) | null) { _onFrozen = fn; }

/**
 * W326：从任意错误体里取「人能读」的文案。
 * 顺序：detail.detail → detail.message → 顶层 message；都没有 → 空串（调用方给中文兜底）。
 * 任何形状都不返回裸 JSON 字符串。
 */
function readableErrorText(body: any): string {
  const d = body?.detail;
  if (typeof d === 'string') return d;
  if (d && typeof d === 'object' && !Array.isArray(d)) {
    const text = [d.detail, d.message, body?.message]
      .find((x: any) => typeof x === 'string' && x.trim());
    if (typeof text === 'string') return text;
  }
  return '';
}

async function _fetch<T>(path: string, init?: RequestInit): Promise<T> {
  const token = getToken();
  const headers: Record<string, string> = {};
  // FormData 上传时不显式设 Content-Type（浏览器自动 multipart boundary）
  const bodyIsFormData = init?.body instanceof FormData;
  if (!bodyIsFormData) {
    headers['Content-Type'] = 'application/json';
  }
  if (token) {
    headers['Authorization'] = `Bearer ${token}`;
  }
  const res = await fetch(`${BASE}${path}`, {
    ...init,
    headers: { ...headers, ...(init?.headers as Record<string, string>) },
  });
  if (res.status === 401) {
    // token 失效/过期 → 清掉本地，触发登录跳转
    clearToken();
    if (_onAuthFail) _onAuthFail();
    // W326：把 status 挂上，调用方按状态判断，不再靠「文案里有没有登录/401」
    const authErr = new Error('登录已失效，请重新登录') as Error & { status?: number; code?: string };
    authErr.status = 401;
    authErr.code = 'UNAUTHORIZED';
    throw authErr;
  }
  if (!res.ok) {
    let msg = `HTTP ${res.status}`;
    let logid: string | undefined;
    // 原始 detail 文案（不含 HTTP 前缀），供 409/422 的语义化提示复用
    let rawDetail = '';
    let errBody: any = null;
    let errCode = '';
    try {
      const j = await res.json();
      errBody = j;
      const d = (j as any)?.detail;
      errCode = String((j as any)?.detail?.code ?? (j as any)?.code ?? '');
      if (errCode === 'PROJECT_FROZEN' && _onFrozen) {
        _onFrozen(typeof d === 'string' ? d : String(d?.detail || '项目已冻结'));
      }
      // FastAPI 的 HTTPException.detail 可能是 string / {message,logid} / 校验错误数组
      if (typeof d === 'string') {
        msg += `: ${d}`;
        rawDetail = d;
      } else if (Array.isArray(d)) {
        const FIELD: Record<string, string> = {
          theme: '主题', genre: '题材', subgenre: '二级题材', audience: '受众',
          target_chapters: '目标章数', words_per_chapter: '每章字数', budget_cny: '预算',
          idempotency_key: '幂等键', content: '正文',
        };
        msg += ': ' + d.map((e: any) => {
          const f = String(e?.loc?.slice(-1)[0] || '');
          const label = FIELD[f] || f || '参数';
          let m = String(e?.msg || '格式不正确');
          if (e?.type === 'less_than_equal') m = `不能大于 ${e?.ctx?.le}`;
          else if (e?.type === 'greater_than_equal') m = `不能小于 ${e?.ctx?.ge}`;
          else if (e?.type === 'missing') m = '必填';
          else if (e?.type === 'string_too_long') m = '长度超过上限';
          else if (e?.type === 'int_parsing' || e?.type === 'float_parsing') m = '必须是数字';
          return `${label}${m}`;
        }).join('；');
        rawDetail = msg.replace(/^HTTP \d+:\s*/, '');
      } else if (d && typeof d === 'object') {
        // W326：后端错误体常见 {detail: {code, detail}} / {message} / {code, message}。
        // 按 detail.detail → detail.message → 顶层 message 取可读文案；
        // 任何形状都不把裸 JSON 甩给用户（用户明确讨厌这种报错）。
        const nested = d as Record<string, any>;
        const readable = readableErrorText(j);
        if (readable) {
          msg += `: ${readable}`;
          rawDetail = readable;
        } else {
          msg += ': 请求失败（后端未给出可读原因）';
          rawDetail = '';
        }
        if (typeof nested.logid === 'string') logid = nested.logid;
      }
    } catch {}
    if (logid) msg += ` (logid=${logid})`;
    // 把 HTTP 状态码与原始 detail 挂到 Error 上：调用方需要区分 409（乐观锁冲突 /
    // 未配置视频模型 / 该阶段已在运行）与 422（依赖链未满足）等语义，不能只靠字符串匹配。
    const err = new Error(msg) as Error & { status?: number; detail?: string; code?: string; body?: any };
    err.status = res.status;
    err.detail = rawDetail;
    err.code = errCode;
    err.body = errBody;
    throw err;
  }
  return (await res.json()) as T;
}

/**
 * 用带鉴权头的 fetch 取回媒体文件，返回可用于 `<audio src>` 的 Blob URL（A-3）。
 *
 * 背景：后端 `/media` 挂载点要求鉴权（`Authorization: Bearer` 头，或 `?token=`），
 * 但 `<audio src="...">` **无法携带请求头** → 直接把 `/media/xxx.mp3` 塞进 src
 * 必然 401（音色试听全线播不出）。这里改为用带鉴权头的 fetch 取回字节再转
 * Blob URL：既不用把 token 暴露在 URL 里，Blob 也天然支持 `<audio>` 拖动进度条。
 *
 * ⚠️ 调用方负责在替换播放源 / 组件卸载时 `URL.revokeObjectURL()`，否则内存泄漏。
 */
export async function fetchMediaObjectUrl(path: string): Promise<string> {
  const token = getToken();
  const headers: Record<string, string> = {};
  if (token) headers['Authorization'] = `Bearer ${token}`;
  const res = await fetch(`${BASE}${path}`, { headers });
  if (res.status === 401) {
    clearToken();
    if (_onAuthFail) _onAuthFail();
    throw new Error('登录已失效，请重新登录');
  }
  if (!res.ok) {
    throw new Error(`音频获取失败: HTTP ${res.status}`);
  }
  const blob = await res.blob();
  return URL.createObjectURL(blob);
}

// ---------- Auth 类型 ----------

export interface UserInfo {
  id: number;
  username: string;
  is_active: boolean;
  created_at: string | null;
}

export interface LoginResp {
  token: string;
  token_type: string;
  expires_at: string;
  user: UserInfo;
}

// ---------- 业务类型 ----------

export interface Voice {
  id: string;
  name: string;
  gender: string;
  /** 部分音色带 description；豆包 用 zh_tags/scene 兜底（见 voiceUtils.voiceDescription） */
  description?: string;
  /** 命名空间：doubao / minimax */
  provider?: string;
  /** doubao 音色字段：child / teen / youth / middle / old */
  age?: string;
  /** doubao 音色字段：适用场景（如 有声书、新闻） */
  scene?: string[];
  /** doubao 音色字段：方言（如 sichuan） */
  dialect?: string;
  /** doubao 音色字段：支持语种（如 ["zh"] / ["en"] / ["zh","en"]）。
   *  试听文案要按它选语种 —— 纯外语音色读中文时上游返回「成功但无音频」。 */
  languages?: string[];
  /** doubao 音色字段：中文标签 */
  zh_tags?: string[];
}

export interface Character {
  name: string;
  gender: string;
  age: string;
  personality: string;
}

export interface DialogueAttr {
  anchor: { text: string; start: number; end: number };
  speaker: string;
  confidence: number;
  text: string;
}

export interface ChapterMeta {
  idx: number;
  title: string;
  text: string;
}

export interface VoiceRec {
  character_name: string;
  suggested_voice_id: string;
  reason: string;
}

// ---------- 灵感（inspiration）：一键创建的 422 专用处理 ----------
//
// POST /api/inspirations/{id}/create 在字段不合法时返回 422 + {detail, missing_fields}，
// 前端需要拿到 missing_fields 弹「补全后创建」弹窗，不能走 _fetch 的统一 throw。
export class InspirationCreateValidationError extends Error {
  missingFields: string[];
  /** 原始错误体：force 理由 422 带 code（ORIGINALITY_FORCE_REASON_*） */
  body?: any;
  code?: string;
  constructor(message: string, missingFields: string[], body?: any) {
    super(message);
    this.name = 'InspirationCreateValidationError';
    this.missingFields = missingFields;
    this.body = body;
    this.code = String((body?.detail && typeof body.detail === 'object' ? body.detail.code : body?.code) || '');
  }
}

async function _inspirationCreate(
  id: number | string,
  body: {
    target_type: 'novel' | 'drama';
    overrides?: Record<string, unknown>;
    /** W258：仅 review 档可人工放行，必须带非空理由（≤200 字） */
    force?: boolean;
    force_reason?: string;
  }
): Promise<InspirationCreateResp> {
  const token = getToken();
  const headers: Record<string, string> = { 'Content-Type': 'application/json' };
  if (token) headers['Authorization'] = `Bearer ${token}`;
  const res = await fetch(`${BASE}/api/inspirations/${id}/create`, {
    method: 'POST',
    headers,
    body: JSON.stringify(body),
  });
  if (res.status === 401) {
    clearToken();
    if (_onAuthFail) _onAuthFail();
    throw new Error('登录已失效，请重新登录');
  }
  if (res.status === 422) {
    let msg = '字段校验未通过';
    let missing: string[] = [];
    try {
      const j: any = await res.json();
      const d = j?.detail;
      const readable = readableErrorText(j);
      if (readable) msg = readable;
      if (Array.isArray(j?.missing_fields)) missing = j.missing_fields.map(String);
      throw new InspirationCreateValidationError(msg, missing, j);
    } catch (e) {
      if (e instanceof InspirationCreateValidationError) throw e;
      /* keep default msg */ }
    throw new InspirationCreateValidationError(msg, missing, null);
  }
  if (!res.ok) {
    let msg = `HTTP ${res.status}`;
    let body: any = null;
    try {
      const j: any = await res.json();
      body = j;
      const d = j?.detail;
      if (typeof d === 'string') msg += `: ${d}`;
      else if (d && typeof d === 'object') {
        // W273：统一错误体 {detail: {code, message | detail}} —— 优先可读文案，不把 JSON 甩给用户
        const text = readableErrorText(j);
        msg += text ? `: ${text}` : ': 请求失败（后端未给出可读原因）';
      }
    } catch { /* ignore */ }
    const err = new Error(msg) as Error & { status?: number; body?: any; code?: string };
    err.status = res.status;
    err.body = body;
    // 真实 code（detail.code 或顶层 code），调用方按 code 判断，不靠文案猜
    err.code = String((body?.detail && typeof body.detail === 'object' ? body.detail.code : body?.code) || '');
    throw err;
  }
  return (await res.json()) as InspirationCreateResp;
}

/** W290：显式重查原创（只对 unknown / unchecked 有效）。429 的 `Retry-After` 头要读出来给界面倒计时。 */
export interface InspirationRecheckResp {
  item_id: number;
  originality_status: string;
  risk_level: string;
  check_id: number;
  elapsed_ms: number;
  candidates: unknown;
  error: string;
  gate_scope?: string;
  min_interval_seconds?: number;
}

/**
 * W291：重查的客户端超时（毫秒）。真实检查单条 53–92 秒，W289 把长查询拆成短查询后可能更长；
 * 150 秒留出余量，同时兜住真正挂死的请求。
 */
export const RECHECK_TIMEOUT_MS = 150_000;

async function _inspirationRecheck(
  id: number | string,
  opts: { signal?: AbortSignal; timeoutMs?: number } = {},
): Promise<InspirationRecheckResp> {
  const token = getToken();
  const headers: Record<string, string> = { 'Content-Type': 'application/json' };
  if (token) headers['Authorization'] = `Bearer ${token}`;
  // 超时与取消要分得清：超时 → err.timeout=true（后端可能仍在跑，不能说「失败」）；
  // 外部取消（组件卸载 / 路由离开）→ err.aborted=true（调用方静默处理）。
  const ctl = new AbortController();
  let timedOut = false;
  const timer = setTimeout(() => { timedOut = true; ctl.abort(); }, opts.timeoutMs ?? RECHECK_TIMEOUT_MS);
  const onOuterAbort = () => ctl.abort();
  if (opts.signal) {
    if (opts.signal.aborted) ctl.abort();
    else opts.signal.addEventListener('abort', onOuterAbort);
  }
  try {
    const res = await fetch(`${BASE}/api/inspirations/${id}/originality/recheck`, { method: 'POST', headers, signal: ctl.signal });
    if (res.status === 401) {
      clearToken();
      if (_onAuthFail) _onAuthFail();
      throw new Error('登录已失效，请重新登录');
    }
    if (!res.ok) {
      let msg = `HTTP ${res.status}`;
      let body: any = null;
      try {
        const j: any = await res.json();
        body = j;
        const d = j?.detail;
        if (typeof d === 'string') msg += `: ${d}`;
        else if (d && typeof d === 'object') {
          const text = readableErrorText(j);
          msg += text ? `: ${text}` : ': 请求失败（后端未给出可读原因）';
        }
      } catch { /* ignore */ }
      const err = new Error(msg) as Error & { status?: number; body?: any; code?: string; retryAfter?: number | null };
      err.status = res.status;
      err.body = body;
      err.code = String((body?.detail && typeof body.detail === 'object' ? body.detail.code : body?.code) || '');
      // Retry-After：只认秒数形式（后端给的就是秒）；HTTP-date 形式解析不出就留给错误体兜底
      const ra = res.headers.get('Retry-After');
      const n = ra == null ? NaN : Number(ra);
      err.retryAfter = Number.isFinite(n) && n > 0 ? Math.ceil(n) : null;
      throw err;
    }
    return (await res.json()) as InspirationRecheckResp;
  } catch (e) {
    if (timedOut) {
      const err = new Error('检查超时') as Error & { timeout?: boolean };
      err.timeout = true;
      throw err;
    }
    if (opts.signal?.aborted) {
      const err = new Error('已取消') as Error & { aborted?: boolean };
      err.aborted = true;
      throw err;
    }
    throw e;
  } finally {
    clearTimeout(timer);
    opts.signal?.removeEventListener('abort', onOuterAbort);
  }
}

/* ---------- 内容可编辑：真实调用位 + 自测用 mock（默认关闭） ---------- */

/** mock 总开关：默认关闭；仅自测时通过 URL `?drama_content_mock=1` 临时打开 */
export const CONTENT_EDITING_MOCK = false;

function contentMockOn(): boolean {
  if (typeof window === 'undefined') return CONTENT_EDITING_MOCK;
  try {
    return CONTENT_EDITING_MOCK
      || new URLSearchParams(window.location.search).get('drama_content_mock') === '1';
  } catch {
    return CONTENT_EDITING_MOCK;
  }
}

function contentMockConflictOn(): boolean {
  if (typeof window === 'undefined') return false;
  try {
    return new URLSearchParams(window.location.search).get('drama_content_mock_conflict') === '1';
  } catch { return false; }
}

/** 内容接口错误：带状态码与完整响应体（409 需要 code/current_version/etag） */
export class ContentApiError extends Error {
  status: number;
  body: any;
  constructor(message: string, status: number, body: any) {
    super(message);
    this.name = 'ContentApiError';
    this.status = status;
    this.body = body;
  }
}

async function _contentFetch<T>(path: string, init?: RequestInit): Promise<T> {
  if (contentMockOn()) return _contentMock<T>(path, init);
  const token = getToken();
  const headers: Record<string, string> = { 'Content-Type': 'application/json' };
  if (token) headers['Authorization'] = `Bearer ${token}`;
  const res = await fetch(`${BASE}${path}`, {
    ...init,
    headers: { ...headers, ...(init?.headers as Record<string, string>) },
  });
  if (res.status === 401) {
    clearToken();
    if (_onAuthFail) _onAuthFail();
    throw new Error('登录已失效，请重新登录');
  }
  if (!res.ok) {
    let body: any = null;
    try { body = await res.json(); } catch { /* 非 JSON 响应 */ }
    // 真实后端：{"detail": {"detail": "…", "code": "…"}}；契约文档：平铺。两种都取内层文案。
    const inner = (body?.detail && typeof body.detail === 'object') ? body.detail : null;
    const detail = (typeof body?.detail === 'string' ? body.detail : '')
      || String(inner?.detail || body?.message || '') || `HTTP ${res.status}`;
    throw new ContentApiError(detail, res.status, body);
  }
  return (await res.json()) as T;
}

/* ---- 自测 mock：严格按契约 §A/§B 的字段形状，仅在开关打开时走到 ---- */
interface _MockTarget { versions: any[]; invalidations: any[]; }
const _contentMockStore = new Map<string, _MockTarget>();

function _mockSeed(type: string, id: string): _MockTarget {
  const key = `${type}:${id}`;
  let t = _contentMockStore.get(key);
  if (t) return t;
  const now = '2026-12-15 18:00:00';
  const content = type === 'shot_prompts'
    ? { image_prompt: '金殿内，沈砚着青色襕衫，立于殿中偏左，45° 侧身看向右侧考官。', video_prompt: '固定中景，机位略低于视线；缓慢抬眼，不要转向镜头。' }
    : type === 'episode_script'
      ? {
        script: { atmosphere: '压抑、肃杀', beats: ['当众除名', '觉醒系统', '立誓'], hook: '系统提示音响起' },
        scenes: [
          { scene_no: '1-1', time: '夜', scene_asset_id: 120, characters: [111, 106], content: '沈砚被当众除名。' },
          { scene_no: '1-2', time: '夜', scene_asset_id: 120, characters: [111], content: '林晚在殿外等他。' },
        ],
      }
      : type === 'episode_outline'
        ? {
          title: '除名之日', logline: '沈砚被除名后觉醒系统。',
          outline: { conflict: '宗门长老逼迫', key_events: ['被除名', '觉醒'], closing_hook: '系统给出第一个任务', characters: ['沈砚', '林晚'] },
        }
        : type === 'volume_outline'
          ? { title: '第一卷 宗门弃徒', summary: '从被除名到第一次打脸。' }
          : type === 'asset_state'
            ? { label: '常态', locked_prompt: '青色襕衫，束发', overrides: {} }
            : type === 'asset_profile'
              ? { name: '沈砚', profile: { role: '主角' }, desc: { locked_prompt: '青色襕衫' }, role_type: 'character', gender: 'male' }
              : { title: '被宗门除名后我靠养猪成圣', logline: '底层逆袭', synopsis: '沈砚被除名后靠养猪成圣。', selling_points: ['反套路金手指', '打脸节奏快'], protagonist: '沈砚', antagonist_force: '宗门长老', theme: '逆袭', hook: '养猪成圣', genre_taste: '玄幻' };
  t = {
    versions: [
      { version: 1, content_hash: 'sha256:aaaa1111', source: 'ai', base_version: null, task_id: 'task_1', edit_note: '', locked: false, created_at: '2026-12-15 10:00:00', content },
      { version: 2, content_hash: 'sha256:bbbb2222', source: 'human', base_version: 1, task_id: '', edit_note: '人工修正：禁止角色看镜头', locked: true, created_at: now, content },
    ],
    invalidations: [],
  };
  _contentMockStore.set(key, t);
  return t;
}

function _contentMock<T>(path: string, init?: RequestInit): T {
  const method = (init?.method || 'GET').toUpperCase();
  const body = init?.body ? JSON.parse(String(init.body)) : {};
  const m = path.match(/^\/api\/drama\/content\/([^/]+)\/([^/?]+)(\/versions(?:\/(\d+))?|\/rollback)?/);
  const im = path.match(/^\/api\/drama\/projects\/([^/]+)\/invalidations/);
  const rm = path.match(/^\/api\/drama\/content-invalidations\/([^/]+)\/resolve/);

  if (rm && method === 'POST') {
    return {
      id: Number(rm[1]), status: body.decision === 'keep_all' ? 'kept_all' : body.decision === 'discard_all' ? 'discarded_all' : 'discarded_selected',
      kept_episode_ids: [], discarded_episode_ids: body.episode_ids || [], discarded_shot_ids: [],
      text_tasks_submitted: 0, media_tasks_submitted: 0,
    } as T;
  }
  if (im) {
    const all: any[] = [];
    _contentMockStore.forEach(v => { all.push(...v.invalidations); });
    return { items: all.filter(x => x.status === 'pending'), total: all.length } as T;
  }
  if (!m) throw new ContentApiError('mock: 未识别路径', 404, { detail: 'mock: 未识别路径' });

  const type = decodeURIComponent(m[1]);
  const id = decodeURIComponent(m[2]);
  const tail = m[3] || '';
  const t = _mockSeed(type, id);
  const cur = t.versions[t.versions.length - 1];

  if (method === 'GET' && tail.startsWith('/versions/')) {
    const v = t.versions.find(x => x.version === Number(m[4]));
    if (!v) throw new ContentApiError('版本不存在', 404, { detail: '版本不存在' });
    return { ...v, target_type: type, target_id: id } as T;
  }
  if (method === 'GET' && tail === '/versions') {
    return { items: t.versions.map(({ content, ...rest }) => rest), total: t.versions.length } as T;
  }
  if (method === 'GET') {
    return {
      target_type: type, target_id: id, version: cur.version,
      content_hash: cur.content_hash, etag: `"v${cur.version}-${cur.content_hash.slice(-8)}"`,
      source: cur.source, locked: cur.locked, content: cur.content,
      updated_at: cur.created_at,
      // 自测用：让集纲带 stale，便于验证「待重生成」徽标渲染（正式接口由后端给）
      stale: type === 'episode_outline',
    } as T;
  }
  if (method === 'PATCH' || tail === '/rollback') {
    const expected = Number(body.expected_version);
    if (contentMockConflictOn() || expected !== cur.version) {
      throw new ContentApiError('内容已被其他修改更新，请刷新后重试', 409, {
        detail: '内容已被其他修改更新，请刷新后重试',
        code: 'CONTENT_VERSION_CONFLICT',
        current_version: cur.version + 1,
        current_content_hash: 'sha256:cccc3333',
        current_updated_at: '2026-12-15T18:30:00Z',
        etag: `"v${cur.version + 1}-cccc3333"`,
      });
    }
    const content = tail === '/rollback'
      ? (t.versions.find(x => x.version === Number(body.to_version)) || cur).content
      : body.content;
    const next = {
      version: cur.version + 1,
      content_hash: `sha256:${String(cur.version + 1).repeat(8).slice(0, 8)}`,
      source: tail === '/rollback' ? 'rollback' : 'human',
      base_version: tail === '/rollback' ? Number(body.to_version) : cur.version,
      task_id: '', edit_note: String(body.edit_note || ''), locked: body.lock !== false,
      created_at: '2026-12-15 18:40:00', content,
    };
    t.versions.push(next);
    const inv = {
      id: 88 + t.invalidations.length, status: 'pending',
      affected_episode_ids: ['ep_c57a8796740547a7', 'ep_002'],
      affected_shot_ids: [123, 124],
      options: ['keep_all', 'discard_all', 'discard_selected'],
    };
    t.invalidations.push(inv);
    return {
      target_type: type, target_id: id, version: next.version,
      content_hash: next.content_hash, etag: `"v${next.version}-${next.content_hash.slice(-8)}"`,
      source: next.source, locked: next.locked, invalidation: inv,
    } as T;
  }
  throw new ContentApiError('mock: 未支持的方法', 405, { detail: 'mock: 未支持的方法' });
}

/* ---------- 出图候选：真实调用位 + 自测 mock（默认关闭） ---------- */

export const DRAMA_QA_MOCK = false;

function qaMockOn(): boolean {
  if (typeof window === 'undefined') return DRAMA_QA_MOCK;
  try {
    return DRAMA_QA_MOCK || new URLSearchParams(window.location.search).get('drama_qa_mock') === '1';
  } catch { return DRAMA_QA_MOCK; }
}

async function _qaFetch<T>(path: string, init?: RequestInit): Promise<T> {
  if (qaMockOn()) return _qaMock<T>(path, init);
  const token = getToken();
  const headers: Record<string, string> = { 'Content-Type': 'application/json' };
  if (token) headers['Authorization'] = `Bearer ${token}`;
  const res = await fetch(`${BASE}${path}`, {
    ...init,
    headers: { ...headers, ...(init?.headers as Record<string, string>) },
  });
  if (res.status === 401) {
    clearToken();
    if (_onAuthFail) _onAuthFail();
    throw new Error('登录已失效，请重新登录');
  }
  if (!res.ok) {
    let body: any = null;
    try { body = await res.json(); } catch { /* 非 JSON */ }
    const inner = (body?.detail && typeof body.detail === 'object') ? body.detail : null;
    const msg = (typeof body?.detail === 'string' ? body.detail : '')
      || String(inner?.detail || '') || `HTTP ${res.status}`;
    const err = new Error(msg) as Error & { status?: number; detail?: string };
    err.status = res.status;
    err.detail = msg;
    throw err;
  }
  return (await res.json()) as T;
}

/* 自测 mock：按生产接口字段形状造数据（blocked + 多候选），仅开关打开时走到 */
const _qaMockStore = new Map<number, any>();

function _qaMock<T>(path: string, init?: RequestInit): T {
  const method = (init?.method || 'GET').toUpperCase();
  const m = path.match(/^\/api\/drama\/shots\/(\d+)\/candidates(?:\/(\d+)\/select)?$/);
  const u = path.match(/^\/api\/drama\/shots\/(\d+)\/unblock$/);
  if (path === '/api/drama/qa/health') return { router: 'drama_qa', status: 'ready', qa_enabled: true } as T;
  if (u && method === 'POST') {
    const id = Number(u[1]);
    const st = _qaMockStore.get(id);
    if (st) { st.image_status = 'pending'; st.error = ''; st.actions = []; }
    return { shot_id: id, image_status: 'pending', image_attempt: st?.image_attempt ?? 3,
             note: '已置 pending，不重置计数；可手动重新生成或等待阶段重跑' } as T;
  }
  if (!m) throw new Error('mock: 未识别路径');
  const shotId = Number(m[1]);
  if (!_qaMockStore.has(shotId)) {
    _qaMockStore.set(shotId, {
      shot_id: shotId, image_status: 'blocked', image_attempt: 3,
      episode_quality_retry_count: 5,
      limits: { per_shot: 3, per_episode: 12, multi_character: false },
      error: 'qa_retry_exhausted: IQ5 同图复用；IQ2 文字缺失',
      actions: ['select_candidate', 'manual_regenerate', 'unblock'],
      candidates: [
        { id: 9001, attempt: 1, kind: 'image', status: 'superseded', path: '/tmp/a1.png', key: 'k1',
          qa_status: 'fail', qa_issues: ['同图复用'], created_at: '2026-12-15 21:00:00', selected_at: null },
        { id: 9002, attempt: 2, kind: 'image', status: 'superseded', path: '/tmp/a2.png', key: 'k2',
          qa_status: 'fail', qa_issues: ['文字缺失'], created_at: '2026-12-15 21:05:00', selected_at: null },
        { id: 9003, attempt: 3, kind: 'image', status: 'superseded', path: '/tmp/a3.png', key: 'k3',
          qa_status: 'pass', qa_issues: [], created_at: '2026-12-15 21:10:00', selected_at: null },
      ],
    });
  }
  const st = _qaMockStore.get(shotId);
  if (m[2] && method === 'POST') {
    const cid = Number(m[2]);
    for (const c of st.candidates) {
      c.status = c.id === cid ? 'selected' : 'superseded';
      c.selected_at = c.id === cid ? '2026-12-15 22:00:00' : c.selected_at;
    }
    st.image_status = 'ready'; st.error = ''; st.actions = [];
    return { shot_id: shotId, candidate_id: cid, image_status: 'ready', image_path: '/tmp/sel.png' } as T;
  }
  return JSON.parse(JSON.stringify(st)) as T;
}

export const api = {
  health: () => _fetch<{ status: string }>('/api/health'),
  voices: (opts?: { tts_provider?: string; free_only?: boolean }) => {
    const qs = new URLSearchParams();
    if (opts?.tts_provider) qs.set('tts_provider', opts.tts_provider);
    if (opts?.free_only) qs.set('free_only', 'true');
    const url = qs.toString() ? `/api/voices?${qs}` : '/api/voices';
    return _fetch<{ voices: Voice[]; count: number }>(url).then(r => r.voices);
  },
  // ---------- Auth ----------
  authLogin: (username: string, password: string) =>
    _fetch<LoginResp>('/api/auth/login', {
      method: 'POST',
      body: JSON.stringify({ username, password }),
    }),
  authMe: () => _fetch<UserInfo>('/api/auth/me'),
  authLogout: () =>
    _fetch<{ ok: boolean }>('/api/auth/logout', { method: 'POST' }),
  authChangePassword: (oldPassword: string, newPassword: string) =>
    _fetch<{ ok: boolean }>('/api/auth/change-password', {
      method: 'POST',
      body: JSON.stringify({ old_password: oldPassword, new_password: newPassword }),
    }),
  // ---------- 业务：TTS 音色试听 ----------
  preview: (text: string, voice_id: string, speed?: number) =>
    _fetch<{ audio_url: string; duration_ms: number; audio_filename: string }>('/api/tts/preview', {
      method: 'POST',
      body: JSON.stringify({ text, voice_id, speed: speed ?? 1.0 }),
    }),

  // ---------- 豆包官方语音模型选项 ----------
  doubaoModelOptions: () => _fetch<DoubaoModelOptions>('/api/doubao/models/options'),

  // ---------- Project 制（项目工作台：唯一入口） ----------

  // 创建项目
  projectCreate: (name: string) =>
    _fetch<ProjectResp>('/api/projects', {
      method: 'POST',
      body: JSON.stringify({ name }),
    }),
  // 项目列表
  projectList: () => _fetch<ProjectListItem[]>('/api/projects'),
  // 项目详情
  projectGet: (id: string) => _fetch<ProjectDetailResp>(`/api/projects/${id}`),
  projectCoverStatus: (id: string) => _fetch<CoverStatus>(`/api/projects/${id}/cover/status`),
  projectCoverGenerate: (id: string) => _fetch<CoverStatus>(`/api/projects/${id}/cover/generate`, { method: 'POST' }),
  projectCoverRemove: (id: string) => _fetch<CoverStatus>(`/api/projects/${id}/cover`, { method: 'DELETE' }),
  projectCoverUpload: (id: string, file: File) => {
    const body = new FormData();
    body.append('file', file);
    return _fetch<CoverStatus>(`/api/projects/${id}/cover/upload`, { method: 'POST', body });
  },
  // 修改项目元信息
  projectUpdate: (id: string, patch: Record<string, any>) =>
    _fetch<ProjectResp>(`/api/projects/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(patch),
    }),
  projectGenerateMetadata: (id: string) =>
    _fetch<ProjectResp>(`/api/projects/${id}/metadata/generate`, { method: 'POST' }),
  // 删除项目
  projectDelete: (id: string) =>
    _fetch<{ ok: boolean }>(`/api/projects/${id}`, { method: 'DELETE' }),
  // 上传 TXT 文件到项目（multipart/form-data，FormData 由浏览器设 Content-Type）
  projectImport: (id: string, file: File) => {
    const fd = new FormData();
    fd.append('file', file);
    return _fetch<ProjectResp>(`/api/projects/${id}/import`, {
      method: 'POST',
      body: fd,
    });
  },
  // 粘贴文本到项目（直接 POST JSON，浏览器粘贴场景）
  projectImportText: (id: string, text: string, filenameHint = 'pasted_text.txt') =>
    _fetch<ProjectResp>(`/api/projects/${id}/import-text`, {
      method: 'POST',
      body: JSON.stringify({ text, filename_hint: filenameHint }),
    }),
  // 公共书库：概览（分类/总量）与书目检索
  libraryInfo: (refresh = false) =>
    _fetch<LibraryInfo>(`/api/library${refresh ? '?refresh=1' : ''}`),
  libraryBooks: (params: { category?: string; q?: string; limit?: number; offset?: number }) => {
    const qs = new URLSearchParams();
    if (params.category) qs.set('category', params.category);
    if (params.q) qs.set('q', params.q);
    qs.set('limit', String(params.limit ?? 40));
    qs.set('offset', String(params.offset ?? 0));
    return _fetch<LibraryBooks>(`/api/library/books?${qs.toString()}`);
  },
  // 从公共书库导入（后端回源 TXT，等价于上传文件）
  projectImportLibrary: (id: string, uid: string) =>
    _fetch<ProjectResp>(`/api/projects/${id}/import-library`, {
      method: 'POST',
      body: JSON.stringify({ uid }),
    }),
  // 触发后端识别（章节/角色/对白归属）：202 Accepted，后台异步执行
  // force/scope：强制重新识别（对已识别完成的书也生效）。scope="dialogue" 只重跑对白归属+情绪（保留角色/润色）；
  // scope="all" 连角色识别等一起重做。
  projectPrepare: (id: string, opts?: { force?: boolean; scope?: 'dialogue' | 'all' }) =>
    _fetch<ProjectPrepareTriggerResp>(`/api/projects/${id}/prepare`, {
      method: 'POST',
      ...(opts ? { body: JSON.stringify(opts) } : {}),
    }),
  // H-2：取消正在运行的识别（不算失败；checkpoint 保留，可断点续跑）
  projectPrepareCancel: (id: string) =>
    _fetch<ProjectPrepareCancelResp>(`/api/projects/${id}/prepare/cancel`, { method: 'POST' }),
  // 任务队列（识别 / 构建两条独立车道）
  queueList: () => _fetch<QueueSnapshot>('/api/queue'),
  queueCancel: (itemId: number) =>
    _fetch<{ ok: boolean }>(`/api/queue/${itemId}`, { method: 'DELETE' }),
  // 拉取章节列表
  projectChapters: (id: string) =>
    _fetch<ChapterSummary[]>(`/api/projects/${id}/chapters`),
  // 拉取单章详情（正文 + 逐行对白归属）
  projectChapterDetail: (id: string, idx: number) =>
    _fetch<ChapterDetail>(`/api/projects/${id}/chapters/${idx}`),
  // 发音规则 CRUD
  pronunciationRules: (id: string) =>
    _fetch<PronunciationRule[]>(`/api/projects/${id}/pronunciation-rules`),
  createPronunciationRule: (id: string, body: PronunciationRuleInput) =>
    _fetch<PronunciationRule>(`/api/projects/${id}/pronunciation-rules`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  updatePronunciationRule: (id: string, ruleId: number, body: PronunciationRuleInput) =>
    _fetch<PronunciationRule>(`/api/projects/${id}/pronunciation-rules/${ruleId}`, {
      method: 'PUT',
      body: JSON.stringify(body),
    }),
  deletePronunciationRule: (id: string, ruleId: number) =>
    _fetch<{ ok: boolean }>(`/api/projects/${id}/pronunciation-rules/${ruleId}`, {
      method: 'DELETE',
    }),
  // 拉取角色列表
  projectCharacters: (id: string) =>
    _fetch<CharacterWithVoice[]>(`/api/projects/${id}/characters`),
  // 修改角色音色（角色不绑定语气：对白语气由逐段 instruction 按内容自动生成）
  projectUpdateCharVoice: (
    projectId: string,
    charId: number,
    voiceId: string,
  ) =>
    _fetch<CharacterResp>(`/api/projects/${projectId}/characters/${charId}`, {
      method: 'PATCH',
      body: JSON.stringify({ voice_id: voiceId }),
    }),
  // 修正一条对白的说话人（LLM 归属错误兜底；confidence 置 1.0）
  projectUpdateDialogueSpeaker: (projectId: string, dialogueId: number, speaker: string) =>
    _fetch<DialogueLine>(`/api/projects/${projectId}/dialogues/${dialogueId}`, {
      method: 'PATCH',
      body: JSON.stringify({ speaker }),
    }),
  // 合成前预估（章节/分段/时长/体积/LLM 调用量，零成本）
  projectEstimate: (projectId: string, speed = 1.0) =>
    _fetch<BuildEstimateResp>(
      `/api/projects/${projectId}/estimate?speed=${speed}`
    ),
  // 项目累计供应商用量（LLM prepare + TTS build）
  projectUsage: (projectId: string) =>
    _fetch<ProjectUsageResp>(`/api/projects/${projectId}/usage`),
  // 单章 LRC 歌词下载（文本不大，直接带 JWT 拉取内容后前端触发保存）
  buildChapterLrc: async (
    projectId: string,
    buildId: string,
    idx: number
  ): Promise<{ filename: string; content: string }> => {
    const token = getToken();
    const r = await fetch(
      `/api/projects/${projectId}/builds/${buildId}/chapters/${idx}/lrc`,
      {
        headers: token ? { Authorization: `Bearer ${token}` } : undefined,
      }
    );
    if (r.status === 401) {
      clearToken();
      if (_onAuthFail) _onAuthFail();
      throw new Error('登录已失效，请重新登录');
    }
    if (!r.ok) {
      let msg = `HTTP ${r.status}`;
      try {
        const j = await r.json();
        if (j?.detail) msg = j.detail;
      } catch { /* ignore */ }
      throw new Error(msg);
    }
    const dispo = r.headers.get('Content-Disposition') || '';
    const m = /filename\*=UTF-8''([^;]+)/.exec(dispo);
    const filename = m ? decodeURIComponent(m[1]) : `第${idx + 1}章.lrc`;
    return { filename, content: await r.text() };
  },
  // 导出整本 SRT 字幕（ZIP，每章一个 .srt；含已完成章节）
  buildSrtZip: async (
    projectId: string,
    buildId: string
  ): Promise<{ filename: string; blob: Blob }> => {
    const token = getToken();
    const r = await fetch(
      `/api/projects/${projectId}/builds/${buildId}/subtitles.srt.zip`,
      { headers: token ? { Authorization: `Bearer ${token}` } : undefined }
    );
    if (r.status === 401) {
      clearToken();
      if (_onAuthFail) _onAuthFail();
      throw new Error('登录已失效，请重新登录');
    }
    if (!r.ok) {
      let msg = `HTTP ${r.status}`;
      try {
        const j = await r.json();
        if (j?.detail) msg = j.detail;
      } catch { /* ignore */ }
      throw new Error(msg);
    }
    const dispo = r.headers.get('Content-Disposition') || '';
    const m = /filename\*=UTF-8''([^;]+)/.exec(dispo);
    const filename = m ? decodeURIComponent(m[1]) : 'SRT字幕.zip';
    return { filename, blob: await r.blob() };
  },
  // 创建 build 任务
  buildCreate: (
    projectId: string,
    args: {
      voice_assignments: Record<string, string>;
      narrator_voice_id: string;
      default_male_voice_id?: string;
      default_female_voice_id?: string;
      speed?: number;
      /** 设置页激活的 TTS 厂商 */
      tts_provider?: 'doubao' | 'minimax';
      /** 旁白情感（英文枚举风格值，空串 = provider 默认） */
      narrator_emotion?: string;
      /** 旁白风格指令（自由文本，豆包支持） */
      narrator_instruction?: string;
    }
  ) =>
    _fetch<BuildResp>(`/api/projects/${projectId}/builds`, {
      method: 'POST',
      body: JSON.stringify(args),
    }),
  // build 列表
  buildList: (projectId: string) =>
    _fetch<BuildListItem[]>(`/api/projects/${projectId}/builds`),
  // build 详情
  buildGet: (projectId: string, buildId: string) =>
    _fetch<BuildDetailResp>(`/api/projects/${projectId}/builds/${buildId}`),
  // build 轮询状态
  buildStatus: (projectId: string, buildId: string) =>
    _fetch<BuildStatusResp>(`/api/projects/${projectId}/builds/${buildId}/status`),
  // 删除 build
  buildDelete: (projectId: string, buildId: string) =>
    _fetch<{ ok: boolean }>(`/api/projects/${projectId}/builds/${buildId}`, {
      method: 'DELETE',
    }),
  // 暂停构建（当前章完成后停，保留断点）
  buildPause: (projectId: string, buildId: string) =>
    _fetch<BuildResp>(`/api/projects/${projectId}/builds/${buildId}/pause`, { method: 'POST' }),
  // 继续已暂停的构建（同 build 断点续跑）
  buildResume: (projectId: string, buildId: string) =>
    _fetch<BuildResp>(`/api/projects/${projectId}/builds/${buildId}/resume`, { method: 'POST' }),
  // 重试失败章节（生成新 build，复用成功章节 MP3，继承原 mode/tts_provider）。
  // H-5：chapters 显式指定要重跑的章（0-based chapter_idx）—— 质检可疑章重跑用
  buildRetryFailed: (projectId: string, buildId: string, chapters?: number[]) =>
    _fetch<BuildResp>(`/api/projects/${projectId}/builds/${buildId}/retry-failed`, {
      method: 'POST',
      body: JSON.stringify({
        force_restart_failed_only: true,
        ...(chapters?.length ? { chapters } : {}),
      }),
    }),
  // ZIP 分片下载 URL（F-7：分片打包后用 shard 指定第几片；P1 #6 一次性签名 token）
  buildDownloadAll: async (projectId: string, buildId: string, shard = 0): Promise<string> => {
    const info = await _fetch<{ url: string }>(
      `/api/media/sign?build_id=${encodeURIComponent(buildId)}&kind=all_zip&idx=${shard}`
    );
    return info.url;
  },
  // 单章 MP3 下载 URL（P1 #6：使用一次性签名 token）
  buildChapterDownload: async (
    projectId: string,
    buildId: string,
    idx: number
  ): Promise<string> => {
    const info = await _fetch<{ url: string }>(
      `/api/media/sign?build_id=${encodeURIComponent(buildId)}&kind=chapter_mp3&idx=${idx}`
    );
    return info.url;
  },
  // 单章 MP3 音频 URL（用于 <audio src> 试听，P1 #6：使用签名 token）
  buildChapterAudioUrl: async (
    projectId: string,
    buildId: string,
    idx: number
  ): Promise<string> => {
    const info = await _fetch<{ url: string }>(
      `/api/media/sign?build_id=${encodeURIComponent(buildId)}&kind=chapter_mp3&idx=${idx}`
    );
    return info.url;
  },
  // F-5：批量签发章节音频 URL（一次为一批可见章节签发，避免逐章往返）
  buildChapterSigns: async (
    projectId: string,
    buildId: string,
    start: number,
    count: number
  ): Promise<Record<number, string>> => {
    const r = await _fetch<{ items: { chapter_idx: number; url: string }[] }>(
      `/api/projects/${projectId}/builds/${buildId}/chapter-signs?start=${start}&count=${count}`
    );
    const out: Record<number, string> = {};
    for (const it of r.items) out[it.chapter_idx] = it.url;
    return out;
  },

  // ---------- 系统设置 ----------
  settingsGet: () => _fetch<SettingItem[]>('/api/settings'),
  settingsUpdate: (updates: Record<string, string | number | boolean | string[]>) =>
    _fetch<{ ok: boolean; updated: string[]; skipped: string[]; note: string }>('/api/settings', {
      method: 'PUT',
      body: JSON.stringify({ updates }),
    }),

  // ---------- 多厂商模型配置 ----------
  providersGet: () => _fetch<ProvidersConfig>('/api/providers'),
  providersUpdate: (cfg: ProvidersConfig) =>
    _fetch<{ ok: boolean; providers: ProviderConfig[]; note?: string }>('/api/providers', {
      method: 'PUT',
      body: JSON.stringify(cfg),
    }),

  // ---------- 科技前沿日报 ----------
  // 日期在 URL 里直接用字符串（后端约定 YYYY-MM-DD），前端不做 Date 时区换算，
  // 避免 UTC/Asia-Shanghai 跨时区把「今天」算成相邻一天。
  dailyConfig: () => _fetch<DailyConfig>('/api/daily/config'),
  // 保存生成偏好（音色 / 信源）；后端校验失败返回 400，detail 直接展示
  dailyConfigUpdate: (patch: { voice_id?: string | null; sources?: DailySourceInput[] }) =>
    _fetch<DailyConfig>('/api/daily/config', {
      method: 'PUT',
      body: JSON.stringify(patch),
    }),
  dailyIssues: (limit = 30) =>
    _fetch<DailyIssueListResp>(`/api/daily/issues?limit=${encodeURIComponent(String(limit))}`),
  dailyIssue: (date: string) =>
    _fetch<DailyIssueDetail>(`/api/daily/issues/${encodeURIComponent(date)}`),
  dailyReview: (date: string, decision: 'approve' | 'reject', note?: string) =>
    _fetch<{ issue: DailyIssue }>(`/api/daily/issues/${encodeURIComponent(date)}/review`, {
      method: 'POST',
      body: JSON.stringify(note ? { decision, note } : { decision }),
    }),
  // 触发生成：后端 202 立即返回；已有任务在跑时抛 HTTP 409（调用方据此提示"正在生成中"）
  dailyRun: (date?: string, maxItems?: number) =>
    _fetch<DailyRunResp>('/api/daily/run', {
      method: 'POST',
      body: JSON.stringify({
        ...(date ? { date } : {}),
        ...(typeof maxItems === 'number' ? { max_items: maxItems } : {}),
      }),
    }),
  dailyRunStatus: () => _fetch<DailyRunStatusResp>('/api/daily/run/status'),
  /** 字幕 LRC 直链（喜马拉雅上传格式，带 JWT query） */
  dailyLrcUrl: (date: string): string => {
    const token = getToken();
    const base = `/api/daily/issues/${encodeURIComponent(date)}/subtitles.lrc`;
    return token ? `${base}?token=${encodeURIComponent(token)}` : base;
  },
  /** 字幕 SRT 直链（带 JWT query；JWT 或 approved 的 feed key 均可） */
  dailySubtitlesUrl: (date: string): string => {
    const token = getToken();
    const base = `/api/daily/issues/${encodeURIComponent(date)}/subtitles.srt`;
    return token ? `${base}?token=${encodeURIComponent(token)}` : base;
  },
  /** 上架包 ZIP 直链（带 JWT query；仅审核通过的期数可导出） */
  dailyExportUrl: (date: string): string => {
    const token = getToken();
    const base = `/api/daily/issues/${encodeURIComponent(date)}/export`;
    return token ? `${base}?token=${encodeURIComponent(token)}` : base;
  },
  /**
   * 音频直链（带 JWT query）。<audio> 无法带 Authorization 头，后端
   * /api/daily/issues/{date}/audio 支持 ?token=，并支持 Range 流式播放 ——
   * 不落 Blob，点开即可秒播（音频是生成时已经合成好的，不是边听边生成）。
   */
  dailyAudioUrl: (date: string): string => {
    const token = getToken();
    const base = `/api/daily/issues/${encodeURIComponent(date)}/audio.mp3`;
    return token ? `${base}?token=${encodeURIComponent(token)}` : base;
  },
  // 连续失败自动熔断后的人工恢复：重置计数并清空 circuit_open
  dailyResetCircuit: () =>
    _fetch<{ ok: boolean; run: DailyRunStatus }>('/api/daily/reset-circuit', {
      method: 'POST',
    }),

  // ---------- AI 小说创作（novel）----------
  novelHealth: () => _fetch<{ enabled: boolean }>('/api/novel/health'),
  novelCreate: (body: Record<string, any>) =>
    _fetch<any>('/api/novel/jobs', { method: 'POST', body: JSON.stringify(body) }),
  novelList: (status?: string) =>
    _fetch<any>(`/api/novel/jobs${status ? `?status=${encodeURIComponent(status)}` : ''}`),
  novelGet: (id: string) => _fetch<any>(`/api/novel/jobs/${id}`),
  novelChapters: (id: string) => _fetch<any>(`/api/novel/jobs/${id}/chapters`),
  novelChapter: (id: string, idx: number) =>
    _fetch<any>(`/api/novel/jobs/${id}/chapters/${idx}`),
  novelStage: (id: string, stage: string, body?: Record<string, any>) =>
    _fetch<any>(`/api/novel/jobs/${id}/stage/${stage}`, {
      method: 'POST',
      body: JSON.stringify(body || {}),
    }),
  // ---------- 小说起名（W405 后端 / W408 前端） ----------
  novelNames: (jobId: string, candidates = 3) =>
    _fetch<NovelNamesResp>(
      `/api/novel/jobs/${encodeURIComponent(jobId)}/names?candidates=${encodeURIComponent(String(candidates))}`,
    ),
  novelNameCandidates: (jobId: string, slot: string, batch = 0, count = 5) =>
    _fetch<NovelNameCandidatesResp>(
      `/api/novel/jobs/${encodeURIComponent(jobId)}/names/candidates?slot=${encodeURIComponent(slot)}&batch=${encodeURIComponent(String(batch))}&count=${encodeURIComponent(String(count))}`,
    ),
  novelNameSelect: (jobId: string, slot: string, name: string, opts?: { locked?: boolean; confirm?: boolean }) => {
    const body: Record<string, unknown> = { name };
    if (opts?.locked != null) body.locked = opts.locked;
    if (opts?.confirm === true) body.confirm = true;
    return _fetch<Record<string, any>>(
      `/api/novel/jobs/${encodeURIComponent(jobId)}/names/${encodeURIComponent(slot)}/select`,
      { method: 'POST', body: JSON.stringify(body) },
    );
  },
  novelNameLock: (jobId: string, slot: string, locked: boolean) =>
    _fetch<Record<string, any>>(
      `/api/novel/jobs/${encodeURIComponent(jobId)}/names/${encodeURIComponent(slot)}/lock`,
      { method: 'POST', body: JSON.stringify({ locked }) },
    ),
  novelNameSkip: (jobId: string, skipped: boolean) =>
    _fetch<Record<string, any>>(
      `/api/novel/jobs/${encodeURIComponent(jobId)}/names/skip`,
      { method: 'POST', body: JSON.stringify({ skipped }) },
    ),
  // W413 一键重抽（两段式）：默认 {confirm:false} 只预览；显式 confirm:true 才写库
  novelNameReroll: (jobId: string, confirm = false) =>
    _fetch<Record<string, any>>(
      `/api/novel/jobs/${encodeURIComponent(jobId)}/names/reroll`,
      { method: 'POST', body: JSON.stringify({ confirm: confirm === true }) },
    ),
  novelToAudiobook: (id: string, triggerBuild = false) =>
    _fetch<any>(`/api/novel/jobs/${id}/to-audiobook?trigger_build=${triggerBuild}`, { method: 'POST' }),
  novelCancel: (id: string) =>
    _fetch<any>(`/api/novel/jobs/${id}/cancel`, { method: 'POST' }),
  novelPause: (id: string) =>
    _fetch<any>(`/api/novel/jobs/${id}/pause`, { method: 'POST' }),
  novelResume: (id: string) =>
    _fetch<any>(`/api/novel/jobs/${id}/resume`, { method: 'POST' }),
  novelOptimizeTheme: (body: Record<string, any>) =>
    _fetch<any>('/api/novel/optimize-theme', { method: 'POST', body: JSON.stringify(body) }),
  novelRecommendChapters: (body: Record<string, any>) =>
    _fetch<any>('/api/novel/recommend-chapters', { method: 'POST', body: JSON.stringify(body) }),
  novelLimits: () => _fetch<any>('/api/novel/limits'),
  novelStatus: (id: string) => _fetch<any>(`/api/novel/jobs/${id}/status`),
  novelPayload: (id: string) => _fetch<any>(`/api/novel/jobs/${id}/payload`),
  novelStats: () => _fetch<any>('/api/novel/stats'),
  novelBatch: (body: Record<string, any>) =>
    _fetch<any>('/api/novel/batch', { method: 'POST', body: JSON.stringify(body) }),
  novelRunAll: (id: string) => _fetch<any>(`/api/novel/jobs/${id}/run-all`, { method: 'POST' }),
  novelPatchBible: (id: string, data: any) =>
    _fetch<any>(`/api/novel/jobs/${id}/bible`, { method: 'PATCH', body: JSON.stringify({ data }) }),
  novelPatchCharacters: (id: string, characters: any[]) =>
    _fetch<any>(`/api/novel/jobs/${id}/characters`, { method: 'PATCH', body: JSON.stringify({ characters }) }),
  novelPatchOutline: (id: string, chapters: any[]) =>
    _fetch<any>(`/api/novel/jobs/${id}/outline`, { method: 'PATCH', body: JSON.stringify({ chapters }) }),
  novelPatchTitle: (id: string, idx: number, title: string, expected_version?: number) =>
    _fetch<any>(`/api/novel/jobs/${id}/chapters/${idx}/title`, { method: 'PATCH', body: JSON.stringify({ title, expected_version }) }),
  novelPatchChapter: (id: string, idx: number, content: string, expected_version?: number) =>
    _fetch<any>(`/api/novel/jobs/${id}/chapters/${idx}`, { method: 'PATCH', body: JSON.stringify({ content, expected_version }) }),
  novelVersion: (id: string, idx: number, version: number) =>
    _fetch<any>(`/api/novel/jobs/${id}/chapters/${idx}/versions/${version}`),
  novelChapterVersions: (id: string, idx: number) =>
    _fetch<any>(`/api/novel/jobs/${id}/chapters/${idx}/versions`),
  novelPublishUrl: (id: string): string => {
    const token = getToken();
    const base = `/api/novel/jobs/${id}/publish-package`;
    return token ? `${base}?token=${encodeURIComponent(token)}` : base;
  },
  novelDelete: (id: string) => _fetch<any>(`/api/novel/jobs/${id}`, { method: 'DELETE' }),
  novelExportUrl: (id: string, format = 'md'): string => {
    const token = getToken();
    const base = `/api/novel/jobs/${id}/export?format=${format}`;
    return token ? `${base}&token=${encodeURIComponent(token)}` : base;
  },

  // ---------- 灵感（inspiration，PS docs/inspiration-ps.md §7） ----------
  // 列表：page/page_size/status/genre_major/q/date_from/date_to；
  // sort 为前端扩展参数（§5.1 要求「综合推荐」降序，§7.1 未定义，后端可忽略）
  inspirationList: (params: {
    page?: number; page_size?: number; status?: string; genre_major?: string;
    q?: string; date_from?: string; date_to?: string; sort?: string;
    include_duplicates?: boolean;
  } = {}) => {
    const qs = new URLSearchParams();
    qs.set('page', String(params.page ?? 1));
    qs.set('page_size', String(params.page_size ?? 20));
    if (params.status) qs.set('status', params.status);
    if (params.genre_major) qs.set('genre_major', params.genre_major);
    if (params.q) qs.set('q', params.q);
    if (params.date_from) qs.set('date_from', params.date_from);
    if (params.date_to) qs.set('date_to', params.date_to);
    if (params.sort) qs.set('sort', params.sort);
    // 默认后端过滤重复项（duplicate_of_id IS NULL）；排查时显式带上
    if (params.include_duplicates) qs.set('include_duplicates', 'true');
    return _fetch<InspirationListResp>(`/api/inspirations?${qs.toString()}`);
  },
  /** W278：顶栏计数专用只读接口（后端未上线时 404/405，调用方降级到列表前 100 条） */
  inspirationStats: () => _fetch<InspirationStatsResp>('/api/inspirations/stats'),
  /**
   * W303：需求地图（候选空槽）。契约形状见 lib/demandMap.ts 顶部注释。
   * 后端未上线时返回 404，调用方据此降级为「接口未就绪」，绝不能拿本地估算顶上。
   */
  demandMap: (days = 7) =>
    _fetch<DemandMapResp>(`/api/demand-map?days=${encodeURIComponent(String(days))}`),
  /** W290：显式重查原创（unknown / unchecked）；409 / 429 按 status 与 Retry-After 处理。W291：150 秒超时 + 可取消 */
  inspirationRecheck: (id: number | string, opts?: { signal?: AbortSignal; timeoutMs?: number }) => _inspirationRecheck(id, opts),
  // 当前生成状态（含运行中 run 的阶段/进度、熔断信息）
  inspirationStatus: () => _fetch<InspirationStatusResp>('/api/inspirations/status'),
  // 手动生成：202 立即返回；已有运行在跑时 409
  inspirationGenerate: () =>
    _fetch<{ run_id: string; started_at: string }>('/api/inspirations/generate', {
      method: 'POST',
      body: JSON.stringify({ trigger: 'manual' }),
    }),
  // 灵感详情：完整字段 + sources 数组
  inspirationGet: (id: number | string) => _fetch<any>(`/api/inspirations/${id}`),
  // 编辑灵感（§7.5 字段；*_json 字段传解析后的 JSON 对象）
  inspirationPatch: (id: number | string, patch: Record<string, unknown>) =>
    _fetch<any>(`/api/inspirations/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(patch),
    }),
  // 淘汰 → {"status":"rejected"}
  inspirationReject: (id: number | string) =>
    _fetch<{ status: string }>(`/api/inspirations/${id}/reject`, { method: 'POST' }),
  // 重新生成 → 202 {run_id, item_id:null}；完成后旧条目 superseded
  inspirationRegenerate: (id: number | string) =>
    _fetch<{ run_id: string; item_id: number | null }>(`/api/inspirations/${id}/regenerate`, {
      method: 'POST',
    }),
  // 一键创建：novel/drama 都只走本接口；422 带 missing_fields 时抛
  // InspirationCreateValidationError，由调用方弹「补全后创建」
  inspirationCreate: (
    id: number | string,
    body: {
      target_type: 'novel' | 'drama';
      overrides?: Record<string, unknown>;
      force?: boolean;
      force_reason?: string;
    },
  ) => _inspirationCreate(id, body),
  // 运行记录
  inspirationRuns: (page = 1, page_size = 20) =>
    _fetch<any>(`/api/inspirations/runs?page=${page}&page_size=${page_size}`),
  inspirationRunGet: (runId: string) => _fetch<any>(`/api/inspirations/runs/${encodeURIComponent(runId)}`),
  inspirationRunRetry: (runId: string) =>
    _fetch<any>(`/api/inspirations/runs/${encodeURIComponent(runId)}/retry`, { method: 'POST' }),
  // 熔断重置
  inspirationResetCircuit: () =>
    _fetch<{ ok: boolean }>('/api/inspirations/reset-circuit', { method: 'POST' }),
  // 来源 CRUD + 测试抓取（测试结果不落库）
  inspirationSources: () => _fetch<any>('/api/inspirations/sources'),
  inspirationSourceCreate: (body: Record<string, unknown>) =>
    _fetch<any>('/api/inspirations/sources', { method: 'POST', body: JSON.stringify(body) }),
  inspirationSourcePatch: (id: number | string, body: Record<string, unknown>) =>
    _fetch<any>(`/api/inspirations/sources/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
  inspirationSourceDelete: (id: number | string) =>
    _fetch<{ ok: boolean }>(`/api/inspirations/sources/${id}`, { method: 'DELETE' }),
  inspirationSourceTest: (id: number | string) =>
    _fetch<{ ok: boolean; count: number; samples: string[]; elapsed_ms: number; error?: string }>(
      `/api/inspirations/sources/${id}/test`, { method: 'POST' }
    ),

  // ---------- 起名（W396，后端 W393 合同） ----------
  // 灵感页「起名」tab 用：GET 类型元数据（10 类 + 各 kind 有效筛选项 + 质量档 + 可用数）；
  // POST 生成候选（无状态、不写库、无付费）。后端未上线时 404，调用方显示「起名服务未就绪」。
  namingKinds: () => _fetch<NamingKindsResp>('/api/naming/kinds'),
  namingGenerate: (body: NamingGenerateReq) =>
    _fetch<NamingGenerateResp>('/api/naming/generate', { method: 'POST', body: JSON.stringify(body) }),
  // W400：名称台账（灵感详情 chip / 选名 / 手填 / 锁定）
  // GET  → {owner_type, owner_id, items:[{slot,kind,name,locked,superseded,...}]}
  // PUT  → {entry, created, changed}；body 必须带 slot/kind/action（见 naming_routes.py）
  namingLedger: (ownerType: string, ownerId: string | number) =>
    _fetch<NamingLedgerResp>(
      `/api/naming/ledger?owner_type=${encodeURIComponent(ownerType)}&owner_id=${encodeURIComponent(String(ownerId))}`,
    ),
  namingLedgerPut: (ownerType: string, ownerId: string | number, body: Record<string, unknown>) =>
    _fetch<NamingLedgerPutResp>(
      `/api/naming/ledger/${encodeURIComponent(ownerType)}/${encodeURIComponent(String(ownerId))}`,
      { method: 'PUT', body: JSON.stringify(body) },
    ),

  // ---------- AI 漫剧（drama，PS docs/ai-manga-ps.md §7） ----------
  // 阶段/任务接口返回 202 + task_id；409 表示乐观锁冲突 / 未配置视频模型 / 该阶段已在运行；
  // 422 表示依赖链未满足。错误对象已带 status/detail（见 _fetch），调用方据此提示。
  dramaStatus: () => _fetch<DramaStatusResp>('/api/drama/status'),
  dramaList: (params: { page?: number; page_size?: number; status?: string; genre_major?: string; q?: string } = {}) => {
    const qs = new URLSearchParams();
    qs.set('page', String(params.page ?? 1));
    qs.set('page_size', String(params.page_size ?? 20));
    if (params.status) qs.set('status', params.status);
    if (params.genre_major) qs.set('genre_major', params.genre_major);
    if (params.q) qs.set('q', params.q);
    return _fetch<DramaListResp>(`/api/drama/projects?${qs.toString()}`);
  },
  dramaCreate: (body: Record<string, unknown>) =>
    _fetch<DramaProject & { idempotent?: boolean }>('/api/drama/projects', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  dramaPatch: (id: string, body: Record<string, unknown>) =>
    _fetch<DramaProject>(`/api/drama/projects/${encodeURIComponent(id)}`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    }),
  dramaAddEpisode: (id: string) =>
    _fetch<DramaEpisode>(`/api/drama/projects/${encodeURIComponent(id)}/episodes`, { method: 'POST' }),
  // 项目详情：含 episodes / assets / episodes_done / queue / 预算与花费
  dramaProject: (id: string) => _fetch<DramaProjectDetail>(`/api/drama/projects/${encodeURIComponent(id)}`),
  // 集详情：含 shots（分镜表 + 图/音/视频状态与 shots_version）
  dramaEpisode: (epId: string) => _fetch<DramaEpisodeDetail>(`/api/drama/episodes/${encodeURIComponent(epId)}`),
  dramaAssets: (id: string) =>
    _fetch<{ items: DramaAsset[] }>(`/api/drama/projects/${encodeURIComponent(id)}/assets`),
  dramaPatchAsset: (assetId: number, body: Record<string, unknown>) =>
    _fetch<DramaAsset>(`/api/drama/assets/${assetId}`, { method: 'PATCH', body: JSON.stringify(body) }),
  dramaRegenAssetImage: (assetId: number, auth?: Record<string, string>) =>
    _fetch<{ asset_id: number; status: string; authorization_id?: number }>(
      `/api/drama/assets/${assetId}/regenerate-image`,
      { method: 'POST', body: auth ? JSON.stringify(auth) : undefined }),
  /**
   * 单状态重出图（W231）：只动该 state_key 的当前最新版本；旧版本保留不覆盖。
   * 单独走 fetch：需要把后端错误体里的 `code`（ASSET_STATE_NOT_FOUND / IMAGE_PROVIDER_MISSING /
   * IMAGE_COST_UNKNOWN / BUDGET_EXCEEDED）原样带给界面，_fetch 只保留 detail 字符串。
   */
  dramaRegenAssetStateImage: async (assetId: number, stateId: number, auth?: Record<string, string>) => {
    const token = getToken();
    const headers: Record<string, string> = { 'Content-Type': 'application/json' };
    if (token) headers['Authorization'] = `Bearer ${token}`;
    const res = await fetch(`${BASE}/api/drama/assets/${assetId}/states/${stateId}/regenerate-image`, {
      method: 'POST', headers, body: auth ? JSON.stringify(auth) : undefined,
    });
    if (res.status === 401) {
      clearToken();
      if (_onAuthFail) _onAuthFail();
      throw new Error('登录已失效，请重新登录');
    }
    if (!res.ok) {
      let body: any = null;
      try { body = await res.json(); } catch { /* 非 JSON */ }
      const err = new Error('state regen failed') as Error & { status?: number; body?: any };
      err.status = res.status;
      err.body = body;
      throw err;
    }
    return (await res.json()) as any;
  },
  // 阶段执行：202 { task_id, status? }
  // 阶段执行：202 { task_id, status?, notice? }
  // outline 为项目级（不带 episode_id）；已有设定时须带 ?force=true（后端 409 人工闸门）
  dramaStage: (id: string, stage: DramaStage, episodeId?: string,
    opts?: { force?: boolean; auth?: Record<string, string> }) =>
    _fetch<{ task_id: string; status?: string; notice?: string; authorization_id?: number }>(
      `/api/drama/projects/${encodeURIComponent(id)}/stage/${stage}${opts?.force ? '?force=true' : ''}`,
      {
        method: 'POST',
        body: JSON.stringify({ ...(episodeId ? { episode_id: episodeId } : {}), ...(opts?.auth || {}) }),
      },
    ),
  // 分镜表 HITL 保存（乐观锁：shots_version 不匹配 → 409）
  dramaPatchShots: (epId: string, shotsVersion: number, shots: DramaShotInput[]) =>
    _fetch<{ shots_version?: number }>(`/api/drama/episodes/${encodeURIComponent(epId)}/shots`, {
      method: 'PATCH',
      body: JSON.stringify({ shots_version: shotsVersion, shots }),
    }),
  dramaRegenShotImage: (shotId: number, auth?: Record<string, string>) =>
    _fetch<{ task_id: string; authorization_id?: number }>(`/api/drama/shots/${shotId}/regenerate-image`,
      { method: 'POST', body: auth ? JSON.stringify(auth) : undefined }),
  dramaRegenShotAudio: (shotId: number, auth?: Record<string, string>) =>
    _fetch<{ task_id: string; authorization_id?: number }>(`/api/drama/shots/${shotId}/regenerate-audio`,
      { method: 'POST', body: auth ? JSON.stringify(auth) : undefined }),
  dramaRegenShotVideo: (shotId: number, auth?: Record<string, string>) =>
    _fetch<{ task_id: string; authorization_id?: number }>(`/api/drama/shots/${shotId}/regenerate-video`,
      { method: 'POST', body: auth ? JSON.stringify(auth) : undefined }),
  dramaSkipShotVideo: (shotId: number) =>
    _fetch<{ ok?: boolean; status?: string }>(`/api/drama/shots/${shotId}/skip-video`, { method: 'POST' }),
  dramaTasks: (id: string, page = 1) =>
    _fetch<DramaTaskListResp>(`/api/drama/projects/${encodeURIComponent(id)}/tasks?page=${page}&page_size=20`),
  dramaUsage: (id: string) =>
    _fetch<{ items: DramaUsageItem[] }>(`/api/drama/projects/${encodeURIComponent(id)}/usage`),
  dramaUnblock: (id: string, auth?: Record<string, string>) =>
    _fetch<DramaProject & { authorization_id?: number }>(
      `/api/drama/projects/${encodeURIComponent(id)}/unblock`,
      { method: 'POST', body: auth ? JSON.stringify(auth) : undefined }),
  dramaCancelTask: (taskId: string) =>
    _fetch<{ task_id: string; status: string }>(`/api/drama/tasks/${encodeURIComponent(taskId)}/cancel`, { method: 'POST' }),
  // 成片下载（旧方案：整文件 fetch 成 Blob 再触发保存；无进度、不可续传）
  // 保留给 ticket 接口未上线时回退，以及其它调用方使用
  dramaDownload: (epId: string, variant: 'storyboard' | 'full', fallbackName: string) =>
    downloadAuthed(`/api/drama/episodes/${encodeURIComponent(epId)}/download?variant=${variant}`, fallbackName),
  /**
   * 成片下载票据：POST 换一张短时效（60s）直链 url，浏览器 <a href> 可原生流式下载
   * （有进度、可续传，无需 Authorization 头）。
   * 返回后端给的 url 原样（相对路径或绝对 URL 均可直接赋给 a.href）。
   * 接口未上线时后端返回 404/501，错误对象带 status，调用方据此回退旧方案。
   */
  dramaDownloadTicket: async (epId: string, variant: 'storyboard' | 'full'): Promise<string> => {
    const d = await _fetch<{ url: string; expires_in?: number }>(
      `/api/drama/episodes/${encodeURIComponent(epId)}/download-ticket?variant=${variant}`,
      { method: 'POST' },
    );
    const url = String(d?.url || '');
    if (!url) throw new Error('下载票据响应缺少 url');
    return url;
  },
  /**
   * W304 旧接口：当前成片的 qa_report（历史无报告返回 `{status:'missing', report:null}`，不是 404）。
   * ⚠ 下载闸门不用它，用 `dramaInspection`（同一份 `completeness.inspect_episode` 结果）。
   */
  dramaQaReport: (epId: string) =>
    _fetch<{ status: 'ok' | 'missing'; report: Record<string, any> | null }>(
      `/api/drama/episodes/${encodeURIComponent(epId)}/qa-report`),
  /**
   * W304：单集终检（9 项必备件逐项状态）——**与下载闸门同源**（`completeness.inspect_episode`）。
   * `status`: blocked（任一 defective）| incomplete（任一 missing / unverifiable）| pass；
   * `legacy: true` = 旧片缺 qa_report/manifest → 闸门放行并标「历史未检」（不等于通过）；
   * `items[]`: {kind,label,required,state,reason,message,source_of_truth,evidence,action}
   */
  dramaInspection: (epId: string, variant?: 'full' | 'storyboard') =>
    _fetch<DramaInspection>(
      `/api/drama/episodes/${encodeURIComponent(epId)}/inspection${variant ? `?variant=${variant}` : ''}`),
  /** W304：主动重检（后端注明「免费、无副作用」，结果与 GET inspection 相同；**不会生成报告**） */
  dramaInspect: (epId: string, variant?: 'full' | 'storyboard') =>
    _fetch<DramaInspection>(
      `/api/drama/episodes/${encodeURIComponent(epId)}/inspect${variant ? `?variant=${variant}` : ''}`,
      { method: 'POST' }),
  // 成片内联预览：同一个 download 接口取字节转 Blob URL，交给 <video> 播放
  dramaPreviewUrl: (epId: string, variant: 'storyboard' | 'full') =>
    fetchMediaObjectUrl(`/api/drama/episodes/${encodeURIComponent(epId)}/download?variant=${variant}`),

  // ---------- 千集导航（阶段 1 冻结契约） ----------
  // 分卷进度：{items:[{seq,title,summary,status,episode_count,text_ready_count,media_ready_count}]}
  dramaVolumes: (id: string) =>
    _fetch<{ items: DramaVolume[] }>(`/api/drama/projects/${encodeURIComponent(id)}/volumes`),
  // 集分页：volume_seq 为空表示全项目；返回 {total, items}
  dramaEpisodes: (id: string, params: { volume_seq?: number; offset?: number; limit?: number } = {}) => {
    const qs = new URLSearchParams();
    if (params.volume_seq != null) qs.set('volume_seq', String(params.volume_seq));
    qs.set('offset', String(params.offset ?? 0));
    qs.set('limit', String(params.limit ?? 50));
    return _fetch<{ total: number; items: DramaEpisodeBrief[] }>(
      `/api/drama/projects/${encodeURIComponent(id)}/episodes?${qs.toString()}`);
  },

  // 旁白音色列表（后端只读接口）。契约：[{id, name, gender, ...}]；
  // 兼容 {items:[...]} 包裹形态，返回统一为数组。接口不可用时由调用方降级为「使用默认音色」。
  dramaVoices: async (): Promise<DramaVoiceOption[]> => {
    const d = await _fetch<any>('/api/drama/voices');
    const list = Array.isArray(d) ? d : (Array.isArray(d?.items) ? d.items : []);
    return list
      .filter((v: any) => v && typeof v.id === 'string' && v.id)
      .map((v: any) => ({
        id: String(v.id),
        name: String(v.name || v.id),
        gender: v.gender ? String(v.gender) : null,
      }));
  },

  // ---------- 项目冻结（W246 契约；后端未上线时字段缺失 → 视为未冻结） ----------
  dramaFreeze: (id: string, reason: string) =>
    _fetch<any>(`/api/drama/projects/${encodeURIComponent(id)}/freeze`, {
      method: 'POST', body: JSON.stringify({ reason }),
    }),
  dramaUnfreeze: (id: string, auth?: Record<string, string>) =>
    _fetch<any>(`/api/drama/projects/${encodeURIComponent(id)}/unfreeze`,
      { method: 'POST', body: auth ? JSON.stringify(auth) : undefined }),

  /**
   * 授权留痕（W316）：审计只读列表。后端未上线时返回 404/501，调用方显示「接口未就绪」。
   * 形状：{ items: [...], total? }，每项带 action_label / reason_label（前端不硬编中文）。
   */
  dramaAuthorizations: (projectId: string, pageSize = 5) =>
    _fetch<{ items: any[]; total?: number }>(
      `/api/drama/authorizations?project_id=${encodeURIComponent(projectId)}&page=1&page_size=${pageSize}`,
      { method: 'GET' }),

  // ---------- 质检可见 + 人工稿（W234 契约；后端未上线时调用方按缺失降级） ----------
  dramaEpisodeQaSummary: (epId: string) =>
    _fetch<any>(`/api/drama/episodes/${encodeURIComponent(epId)}/qa-summary`, { method: 'GET' }),
  /** 保存 / 清除人工稿：传 null 表示清除（后端契约：字段名 image_prompt，空串=清除、缺省=不改） */
  dramaShotPromptOverride: (shotId: number, override: string | null) =>
    _fetch<any>(`/api/drama/shots/${shotId}/prompt-override`, {
      method: 'PUT', body: JSON.stringify({ image_prompt: override ?? '' }),
    }),

  // ---------- 出图候选与 blocked 放行（生产接口；mock 仅自测时开） ----------
  dramaShotCandidates: (shotId: number) =>
    _qaFetch<any>(`/api/drama/shots/${shotId}/candidates`, { method: 'GET' }),
  dramaSelectCandidate: (shotId: number, candidateId: number) =>
    _qaFetch<any>(`/api/drama/shots/${shotId}/candidates/${candidateId}/select`, { method: 'POST' }),
  /** W322：放行质检阻断必须带授权理由（action=qa_unblock，后端缺 code 时默认 other） */
  dramaUnblockShot: (shotId: number, auth?: { reason_code: string; reason_text: string }) =>
    _qaFetch<any>(`/api/drama/shots/${shotId}/unblock`, {
      method: 'POST', body: JSON.stringify(auth || {}),
    }),
  dramaQaHealth: () => _qaFetch<any>('/api/drama/qa/health', { method: 'GET' }),

  // ---------- 内容可编辑（契约 §A / §B；接口未上线时由 mock 开关兜底） ----------
  dramaContentGet: (targetType: string, targetId: string) =>
    _contentFetch<any>(`/api/drama/content/${targetType}/${encodeURIComponent(targetId)}`, { method: 'GET' }),
  dramaContentPatch: (targetType: string, targetId: string, body: Record<string, unknown>) =>
    _contentFetch<any>(`/api/drama/content/${targetType}/${encodeURIComponent(targetId)}`, {
      method: 'PATCH', body: JSON.stringify(body),
    }),
  dramaContentVersions: (targetType: string, targetId: string, page = 1, pageSize = 20) =>
    _contentFetch<any>(
      `/api/drama/content/${targetType}/${encodeURIComponent(targetId)}/versions?page=${page}&page_size=${pageSize}`,
      { method: 'GET' },
    ),
  dramaContentVersion: (targetType: string, targetId: string, version: number) =>
    _contentFetch<any>(
      `/api/drama/content/${targetType}/${encodeURIComponent(targetId)}/versions/${version}`,
      { method: 'GET' },
    ),
  dramaContentRollback: (targetType: string, targetId: string, body: Record<string, unknown>) =>
    _contentFetch<any>(`/api/drama/content/${targetType}/${encodeURIComponent(targetId)}/rollback`, {
      method: 'POST', body: JSON.stringify(body),
    }),
  dramaInvalidations: (dramaId: string, status = 'pending') =>
    _contentFetch<any>(`/api/drama/projects/${encodeURIComponent(dramaId)}/invalidations?status=${status}`, { method: 'GET' }),
  dramaResolveInvalidation: (invalidationId: number | string, body: Record<string, unknown>) =>
    _contentFetch<any>(`/api/drama/content-invalidations/${invalidationId}/resolve`, {
      method: 'POST', body: JSON.stringify(body),
    }),

  // ---------- 漫剧媒体（图片/音频/视频：需带鉴权头 → fetch 成 Blob URL） ----------
  // 契约：GET /api/drama/shots/{id}/image|audio|video、GET /api/drama/assets/{id}/image。
  // <img>/<audio>/<video> 无法带 Authorization 头，统一走 fetchMediaObjectUrl。
  dramaMedia: (kind: 'shot-image' | 'shot-audio' | 'shot-video' | 'asset-image', id: number) => {
    const path =
      kind === 'shot-image' ? `/api/drama/shots/${id}/image`
        : kind === 'shot-audio' ? `/api/drama/shots/${id}/audio`
          : kind === 'shot-video' ? `/api/drama/shots/${id}/video`
            : `/api/drama/assets/${id}/image`;
    return fetchMediaObjectUrl(path);
  },
  // 兼容旧调用（灵感一键创建后跳转的占位页已下线，保留别名避免其他模块引用失效）
  dramaGet: (id: string) => _fetch<any>(`/api/drama/projects/${encodeURIComponent(id)}`),

  // ---------- 漫剧起名（W399 后端 / W405 前端） ----------
  dramaNames: (dramaId: string, candidates = 3) =>
    _fetch<DramaNamesResp>(
      `/api/drama/projects/${encodeURIComponent(dramaId)}/names?candidates=${encodeURIComponent(String(candidates))}`,
    ),
  dramaNameCandidates: (dramaId: string, slot: string, batch = 0, count = 5) =>
    _fetch<DramaNameCandidatesResp>(
      `/api/drama/projects/${encodeURIComponent(dramaId)}/names/candidates?slot=${encodeURIComponent(slot)}&batch=${encodeURIComponent(String(batch))}&count=${encodeURIComponent(String(count))}`,
    ),
  dramaNameSelect: (dramaId: string, slot: string, name: string, locked?: boolean) =>
    _fetch<Record<string, any>>(
      `/api/drama/projects/${encodeURIComponent(dramaId)}/names/${encodeURIComponent(slot)}/select`,
      { method: 'POST', body: JSON.stringify(locked == null ? { name } : { name, locked }) },
    ),
  dramaNameLock: (dramaId: string, slot: string, locked: boolean) =>
    _fetch<Record<string, any>>(
      `/api/drama/projects/${encodeURIComponent(dramaId)}/names/${encodeURIComponent(slot)}/lock`,
      { method: 'POST', body: JSON.stringify({ locked }) },
    ),
  dramaNameSkip: (dramaId: string, skipped: boolean) =>
    _fetch<Record<string, any>>(
      `/api/drama/projects/${encodeURIComponent(dramaId)}/names/skip`,
      { method: 'POST', body: JSON.stringify({ skipped }) },
    ),
};

// ---------- 公共书库（从书库导入） ----------

export interface LibraryCategory {
  name: string;
  slug: string;
  count: number;
  chapters?: number;
  txt_bytes?: number;
}

export interface LibraryInfo {
  name: string;
  prefix: string;
  generated_at: string;
  totals: Record<string, number>;
  categories: LibraryCategory[];
  cached_at: number;
}

export interface LibraryBook {
  uid: string;
  title: string;
  author: string;
  category: string;
  category_slug: string;
  chapter_count: number;
  word_count: number;
  size_bytes: number;
  status: string;
}

export interface LibraryBooks {
  total: number;
  items: LibraryBook[];
}

// ---------- Project 制类型定义 ----------

// 创建/更新项目后返回的精简结构
export interface ProjectResp {
  project_id: string;
  name: string;
  book_title: string | null;
  status: string;
  source_filename: string | null;
  chapter_count: number;
  cover_color: string;
  created_at: string;
  updated_at: string;
}

// 项目列表项
export interface ProjectListItem {
  project_id: string;
  name: string;
  book_title: string | null;
  status: string;
  source_filename: string | null;
  chapter_count: number;
  cover_color: string;
  created_at: string;
  updated_at: string;
  /** prepare 阶段当前 stage（列表页快速显示）。也会同步出现在 prepare_progress.stage。 */
  prepare_stage?: string | null;
  /** prepare 进度白名单：刷新/重开标签页后列表直接显示进度条 & 阶段，无需进详情。 */
  prepare_progress?: PrepareProgress | null;
  /** 构建进度（存在 queued/running 的 build 时填充，status 同时映射为 synthesizing） */
  build_completed?: number | null;
  build_total?: number | null;
}

export interface XimalayaTags {
  content_category?: string;
  audience?: string;
  genre?: string;
  sub_genre?: string;
  plot?: string[];
  love?: string[];
  role?: string[];
  style?: string[];
  background?: string[];
  extra?: string[];
}

// 项目详情
export interface ProjectDetailResp {
  project_id: string;
  name: string;
  book_title: string | null;
  status: string;
  source_filename: string | null;
  source_file_size: number | null;
  chapter_count: number;
  cover_color: string;
  description: string | null;
  /** 逗号分隔的标签字符串（后端 schema 为 `str | None`，非数组；展示时用 splitTags 拆分） */
  tags: string | null;
  book_category: string | null;
  selling_points: string | null;
  /** 喜马拉雅专辑标签（内容分类/受众/题材/情节/角色/风格/背景/自定义） */
  ximalaya_tags?: XimalayaTags | null;
  has_cover: boolean;
  cover_status: string | null;
  cover_progress: number;
  cover_error: string | null;
  default_narrator_voice_id: string | null;
  default_speed: number | null;
  created_at: string;
  updated_at: string;
  chapters: ChapterSummary[];
  characters: CharacterWithVoice[];
  last_build: BuildBrief | null;
  // prepare 阶段进度（stage / last_error / 各子阶段计数），失败时带具体错误
  prepare_progress: PrepareProgress | null;
}

// prepare 阶段进度（从 DB progress_json 透传，字段名与后端 progress_json 白名单对齐）
export interface PrepareProgress {
  version?: number;
  stage?: string; // start / split / characters / dedup / dialogues / voice_recs / done / cancelled
  started_at?: string;
  updated_at?: string;
  // 失败时：具体错误类型 + 消息 + 时间
  last_error?: string;
  last_error_at?: string;
  last_error_type?: string;
  prev_error?: { at?: string; msg?: string };
  /** H-2：用户取消的时间戳（stage=cancelled 时出现） */
  cancelled_at?: string;
  /** 服务重启/看门狗自动恢复次数（>0 时前端显示"♻ 自动恢复 × N"） */
  restart_count?: number;
  // 角色识别进度
  char_slice_total?: number;
  char_slice_completed_n?: number;
  /** H-25 方案一：角色识别来源 —— polish_mentions=润色名单聚合（零切片）/
   *  mixed=名单 + 未覆盖章切片回退 / full_scan=无名单全量切片（旧路径） */
  char_source?: 'polish_mentions' | 'mixed' | 'full_scan';
  /** 润色名单覆盖的章数（char_source != full_scan 时有值） */
  char_mention_covered_n?: number;
  char_current_slice?: { idx: number; slice_len?: number } | null;
  char_failed_slices?: Record<string, { slice_idx: number; slice_len?: number; retries?: number; last_err?: string }>;
  char_failed_slices_n?: number;
  char_full_text_len?: number;
  dedup_done?: boolean;
  // 对白归属进度
  dialogue_total_batches?: number;
  dialogue_completed_batches_count?: number;
  dialogue_failed_batch_count?: number;
  dialogue_total_chapters?: number;
  dialogue_completed_chapters_count?: number;
  dialogue_completed_chapters_n?: number;
  dialogue_failed_batches?: Record<string, any>;
  dialogue_failed_batches_n?: number;
  dialogue_total_dialogues?: number;
  // 音色推荐进度
  voice_recs_done?: boolean;
  voice_recs_count?: number;
  voice_recs_missing_count?: number;
  /** 润色纠错（POLISH_ENABLED）：本次 prepare 的润色统计（未润色章数 > 0 时需提示用户） */
  polish_total?: number;
  polish_changed_n?: number;
  polish_reused_n?: number;
  polish_rejected_n?: number;
  /** 3 次重试仍失败、该章保留原文的章数（可补跑：重跑 prepare 自动重试） */
  polish_failed_n?: number;
  /** H-26：422 内容审核拒绝章数（重跑 prepare 不会自动补跑，文本保留原文） */
  polish_content_rejected_n?: number;
  /** H-26：被审核拒绝的章号列表（1-based） */
  polish_content_rejected_chapters?: number[];
  /** H-3：LLM 调用量/耗时估算（prepare 开始后即有，前端显示「预计多久」） */
  llm_estimate?: LlmEstimate | null;
  /** H-13：各阶段耗时（started_ms 为 epoch ms；elapsed_ms 阶段完成时写死，
   * 进行中缺失 → 前端用 server_now_ms 实时算，秒级跳动） */
  stage_timings?: Record<string, { started_ms?: number; elapsed_ms?: number }>;
  /** H-13：progress 写库时刻（epoch ms），前端校准本机时钟偏差 */
  server_now_ms?: number;
}

/** H-3：prepare 的 LLM 调用量估算（按当前 settings 的批量口径） */
export interface LlmEstimate {
  total_calls: number;
  char_calls: number;
  dialogue_calls: number;
  instruction_calls: number;
  polish_calls: number;
  chapters: number;
  total_chars: number;
  concurrency: number;
  /** 保守估算（每次 40s / 并发）；实际取决于模型速度 */
  est_hours: number;
}

// prepare 触发立即返回（HTTP 202 Accepted）
export interface ProjectPrepareTriggerResp {
  project_id: string;
  status: string;
  message: string;
  prepare_progress?: PrepareProgress | null;
}

// H-2：取消 prepare 的返回（cancelled=false 表示当前没有在跑的任务）
export interface ProjectPrepareCancelResp {
  project_id: string;
  cancelled: boolean;
  status: string;
  message: string;
  prepare_progress?: PrepareProgress | null;
}

// 章节摘要
export interface ChapterSummary {
  idx: number;
  title: string;
  text_len: number;
}

export interface DialogueLine {
  /** ProjectDialogue.id，逐行修正说话人时回传 */
  id: number;
  segment_index: number;
  anchor_text: string;
  speaker: string;
  text: string;
  confidence: number;
  /** 逐段语音指令（豆包 2.0 context_texts）：prepare 阶段由 LLM 生成，合成时随该段下发；空串=不下发 */
  instruction?: string;
}

export interface ChapterDetail {
  idx: number;
  title: string;
  text: string;
  dialogues: DialogueLine[];
}

export interface PronunciationRule {
  id: number;
  project_id: string;
  character_id: number | null;
  rule_type: 'alias' | 'regex';
  pattern: string;
  replacement: string;
  priority: number;
  enabled: boolean;
  note: string;
}

export interface PronunciationRuleInput {
  character_id: number | null;
  rule_type: 'alias' | 'regex';
  pattern: string;
  replacement: string;
  priority: number;
  enabled: boolean;
  note: string;
}

// 角色（含已分配音色）。角色不绑定语气：对白语气由逐段 instruction 按内容自动生成
export interface CharacterWithVoice {
  id: number;
  name: string;
  gender: string;
  age: string;
  personality: string;
  canonical_name: string | null;
  assigned_voice_id: string | null;
}

// 最近一次 build 的摘要
export interface BuildBrief {
  build_id: string;
  status: string;
  completed_chapters: number;
  total_chapters: number;
  created_at: string;
}

// prepare 接口返回
export interface ProjectPrepareResp {
  project_id: string;
  book_title: string | null;
  total_chapters: number;
  chapters: ChapterSummary[];
  characters: any[];
  voice_recommendations: any[];
}

// 修改角色音色后返回
export interface CharacterResp {
  id: number;
  name: string;
  assigned_voice_id: string | null;
}

// H-4：构建结构化进度（progress_meta_json 透出）。
// phase：synthesizing（合成中）→ packaging（打包中，含分片进度）→ done
// rate_ch_per_min 只统计真实合成的章；eta_secs 无样本（<2 章）时为 null。
export interface BuildProgressMeta {
  phase?: string | null;
  rate_ch_per_min?: number | null;
  remaining?: number | null;
  eta_secs?: number | null;
  shard_done?: number | null;
  shard_total?: number | null;
  quality?: QualityReport | null;
  /** H-13：当前 phase 起点（epoch ms）；进行中耗时 = server_now_ms - phase_started_ms */
  phase_started_ms?: number | null;
  /** H-13：已完成 phase → 最终耗时 ms（如 { synthesizing: 730000, packaging: 12000 }） */
  completed_timings?: Record<string, number> | null;
  /** H-13：meta 写库时刻（epoch ms），前端校准时钟 */
  server_now_ms?: number | null;
}

// H-5：可疑章（时长/字数比、对白漏识别、未知/低置信说话人等）
export interface SuspiciousChapter {
  chapter_idx: number;
  chars: number;
  duration_ms: number | null;
  chars_per_sec: number | null;
  reasons?: string[];
  quote_count?: number | null;
  dialogue_count?: number | null;
  low_conf_ratio?: number | null;
  unknown_ratio?: number | null;
}

// H-5：build 终态质检摘要
export interface QualityReport {
  suspicious: SuspiciousChapter[];
  failed_n: number;
  checked_n: number;
}

// build 列表项
export interface BuildListItem {
  build_id: string;
  status: string;
  total_chapters: number;
  completed_chapters: number;
  started_at: string | null;
  completed_at: string | null;
  created_at: string;
  /** 构建模式（多播剧 Seed-Audio 已下线，当前恒为 classic） */
  mode?: 'classic' | null;
  /** 设置页激活的 TTS 厂商 */
  tts_provider?: 'doubao' | 'minimax' | null;
  /** TTS 用量（真实供应商调用，不含缓存命中） */
  tts_calls?: number;
  tts_chars?: number;
  /** H-4：结构化进度（构建行直接用服务端 eta_secs，替换 naive 估算） */
  meta?: BuildProgressMeta | null;
}

// ZIP 分片（F-7：章节数超过分片阈值时会有多片，每片自包含）
export interface ZipShard {
  idx: number;
  filename: string;
  url: string;
  /** 1-based，便于直接显示「第001-050章」 */
  start_chapter: number;
  end_chapter: number;
  size_kb: number | null;
}

// build 详情
export interface BuildDetailResp {
  build_id: string;
  project_id: string;
  status: string;
  progress_msg: string | null;
  total_chapters: number;
  completed_chapters: number;
  narrator_voice_id: string | null;
  speed: number | null;
  zip_url: string | null;
  /** F-7：ZIP 分片清单（单包时长度为 1；老数据可能为空 → 按 zip_url 兜底） */
  zip_shards?: ZipShard[];
  total_size_kb: number | null;
  total_duration_sec: number | null;
  started_at: string | null;
  completed_at: string | null;
  created_at: string;
  mode?: 'classic' | null;
  tts_provider?: 'doubao' | 'minimax' | null;
  failed_chapters?: number[] | null;
  is_retry?: boolean;
  tts_calls?: number;
  tts_chars?: number;
  /** H-4：结构化进度（phase / rate / eta / 分片进度） */
  meta?: BuildProgressMeta | null;
  /** H-5：终态质检摘要（可疑章清单，供逐章重跑） */
  quality_report?: QualityReport | null;
  artifacts: BuildArtifactResp[];
}

// 合成前预估（GET /projects/{id}/estimate）
export interface BuildEstimateResp {
  chapter_count: number;
  total_chars: number;
  est_tts_segments: number;
  est_audio_minutes: number;
  est_zip_mb: number;
  est_llm_calls: number;
  prepared: boolean;
  has_dialogues: boolean;
  /** 计费字符数：实际下发给 TTS 的文本字数（含标点、含标题；不含语音指令文字） */
  tts_chars: number;
  /** 单价（元/字），后端下发，避免前端写死 */
  price_per_char_cny: number;
  /** 预估合成费用（元）= tts_chars × 单价 */
  est_tts_cost_cny: number;
}

// 项目累计供应商用量（GET /projects/{id}/usage）
export interface ProjectUsageResp {
  llm_calls: number;
  llm_chars: number;
  tts_calls: number;
  tts_chars: number;
  recent: {
    id: number;
    kind: 'llm' | 'tts';
    detail: string;
    calls: number;
    chars: number;
    build_id: string | null;
    created_at: string | null;
  }[];
}

// build 单章产物
export interface BuildArtifactResp {
  chapter_idx: number;
  title: string;
  status: string;
  audio_url: string | null;
  duration_ms: number | null;
  error_msg: string | null;
}

// build 状态轮询响应
export interface BuildStatusResp {
  build_id: string;
  status: string;
  progress_msg: string | null;
  completed_chapters: number;
  total_chapters: number;
  mode?: 'classic' | null;
  tts_provider?: 'doubao' | 'minimax' | null;
  failed_chapters?: number[] | null;
  /** H-4：结构化进度（phase / rate / eta / 分片进度） */
  meta?: BuildProgressMeta | null;
  artifacts: BuildArtifactResp[];
}

// 创建 build 后返回
export interface BuildResp {
  build_id: string;
  project_id: string;
  status: string;
  total_chapters: number;
  completed_chapters: number;
  created_at: string;
  mode?: 'classic' | null;
  tts_provider?: 'doubao' | 'minimax' | null;
  progress_msg?: string | null;
}

// 任务队列（识别 prepare / 构建 build 两条独立车道，各自串行 1 并发）
export interface QueueItem {
  id: number;
  kind: 'prepare' | 'build';
  project_id: string;
  project_name: string;
  build_id: string | null;
  status: 'queued' | 'running';
  position: number;
  created_at?: string | null;
  started_at?: string | null;
}
export interface QueueSnapshot {
  items: QueueItem[];
  counts: {
    prepare_running: number;
    prepare_queued: number;
    build_running: number;
    build_queued: number;
  };
}

// ---------- 系统设置 ----------
export interface SettingItem {
  key: string;
  value: string | number | boolean | string[] | null;
  type: 'str' | 'int' | 'bool' | 'list[str]' | 'json';
  group: string;
  label: string;
  readonly: boolean;
}

// ---------- 多厂商模型配置 ----------
export interface ProviderModel {
  id: string;
  label: string;
  /** 视频模型 kind=video（AI 漫剧用；无 key 时也可配置，激活指针为空即降级） */
  kind: 'tts' | 'llm' | 'image' | 'video';
  /** 仅 LLM：是否开启思考模式（默认关闭）。 */
  thinking?: boolean;
}
export interface ProviderConfig {
  id: string;
  label: string;
  enabled: boolean;
  api_key: string;
  base_url: string;
  tts_endpoint?: string;
  // 豆包专用凭据（其余厂商可忽略）。GET 时敏感字段一律为 "***LAST4" 占位或空。
  secret?: string;
  app_id?: string;
  // 豆包专用端点：可填 path（以 / 开头，自动拼 base_url）或完整 URL。
  tts_v3_endpoint?: string;
  // 敏感字段的「是否已配置」标记（GET 时后端附带；值为真表示库里已有非空值）
  api_key_configured?: boolean;
  secret_configured?: boolean;
  app_id_configured?: boolean;
  extra_headers?: Record<string, string>;
  models: ProviderModel[];
}
export interface ActiveModel {
  provider_id: string | null;
  model_id: string | null;
}
export interface ProvidersConfig {
  providers: ProviderConfig[];
  active: {
    tts: ActiveModel;
    llm: ActiveModel;
    image: ActiveModel;
    /** 视频模型激活指针（可选：老配置里可能没有该键） */
    video?: ActiveModel;
  };
}

export interface CoverStatus {
  status: string;
  progress: number;
  error?: string | null;
  has_cover?: boolean;
}

// ---------- 豆包模型选项（静态枚举，前端启动时拉一次） ----------
export interface ModelOption {
  id: string;
  label: string;
  description: string;
  deprecated: boolean;
  doc_url: string;
}
export interface DoubaoModelOptions {
  tts_resource_ids: ModelOption[];
}

// =====================================================================
// 科技前沿日报（GET/POST /api/daily/*）
// =====================================================================

/** 日报状态：draft=待审 / approved=已通过 / rejected=已退回 / failed=生成失败 */
export type DailyIssueStatus = 'draft' | 'approved' | 'rejected' | 'failed';

export interface DailyIssue {
  /** YYYY-MM-DD（直接用字符串，避免时区换算） */
  date: string;
  title: string;
  status: DailyIssueStatus;
  /** 音频总时长（毫秒） */
  duration_ms: number;
  /** 当期收录的选题条目数 */
  item_count: number;
  created_at: string;
  reviewed_at: string | null;
  review_note: string | null;
  error: string | null;
  has_audio: boolean;
  /** 是否已有生成好的 SRT（老期数会按字数比例兜底生成） */
  has_subtitles?: boolean;
}

/** 选题明细（详情页「选题明细」Tab） */
export interface DailyTopic {
  title: string;
  /** 外媒选题的英文原标题（翻译后保留追溯） */
  title_original?: string | null;
  /** 外媒选题的英文原摘要 */
  summary_original?: string | null;
  url: string;
  source: string;
  score: number;
  /** 各维度打分（如 novelty / impact / relevance），原样透传 */
  dims: Record<string, number>;
  reasons: string[];
  summary: string;
}

export interface DailyIssueDetail {
  issue: DailyIssue;
  shownotes_md: string;
  script_md: string;
  meta: {
    topics: DailyTopic[];
    stats: Record<string, any>;
    /** 本期实际使用的音色（生成时快照） */
    voice?: { id: string; name: string | null };
  };
  feed_url: string;
}

export interface DailyIssueListResp {
  items: DailyIssue[];
  total: number;
}

export interface DailySource {
  name: string;
  url: string;
  enabled: boolean;
  /** 是否为页面添加的自定义信源（内置源只能停用，不能删除） */
  custom: boolean;
}

/** 日报可选音色（当前激活 TTS 厂商的音色表） */
export interface DailyVoiceOption {
  id: string;
  name: string;
  gender: string;
  provider: string;
  /** 适用场景（如 新闻 / 有声书） */
  scene?: string[] | string;
  description?: string;
}

/** PUT /api/daily/config 的信源入参（custom 由后端按内置源表计算） */
export interface DailySourceInput {
  name: string;
  url: string;
  enabled: boolean;
}

export interface DailyConfig {
  show: {
    title: string;
    description: string;
    author: string;
    cover_url: string | null;
  };
  target_minutes: number;
  sources: DailySource[];
  llm_enabled: boolean;
  tts_voice_id: string;
  output_dir: string;
  feed_ready: boolean;
  /** 是否设置了 feed 访问 key（前端不展示 key 本身，只提示需要加 ?key=） */
  feed_key_set: boolean;
  /** 订阅地址（详情接口也会返回，这里作为兜底） */
  feed_url?: string;
  /** 当前生效的播报音色（页面保存的偏好 / 服务端默认） */
  voice_id: string;
  /** 音色名（可能为空：音色不在当前厂商列表里） */
  voice_name: string | null;
  /** 当前 TTS 厂商可选音色 */
  voices: DailyVoiceOption[];
  /** 熔断状态：连续失败 N 期后自动停更 */
  circuit: { open: boolean; failures: number };
  /** 生成后自动发布（无人工审核） */
  auto_publish?: boolean;
}

export type DailyRunState = 'idle' | 'running' | 'success' | 'failed';

/** GET /api/daily/run/status 的 run 对象 */
export interface DailyRunStatus {
  status: DailyRunState;
  stage: string | null;
  /** 进度：后端可能给 0–1 或 0–100，前端展示时统一归一化为百分比 */
  progress: number;
  started_at: string | null;
  finished_at: string | null;
  error: string | null;
  date: string | null;
  log_tail: string[];
  stats: Record<string, any>;
  /** 连续失败期数（成功一次清零） */
  consecutive_failures: number;
  /** 熔断中：true 时后端拒绝新的生成任务，需人工重置 */
  circuit_open: boolean;
}

export interface DailyRunStatusResp {
  run: DailyRunStatus;
}

/** POST /api/daily/run → 202 { run_id, started_at } */
export interface DailyRunResp {
  run_id: string;
  started_at: string;
}

/** 带鉴权头的文件下载（不再把 token 放 URL）。 */
export async function downloadAuthed(path: string, fallbackName: string): Promise<void> {
  const token = getToken();
  const headers: Record<string, string> = {};
  if (token) headers['Authorization'] = `Bearer ${token}`;
  const res = await fetch(`${BASE}${path}`, { headers });
  if (res.status === 401) {
    clearToken();
    if (_onAuthFail) _onAuthFail();
    throw new Error('登录已失效，请重新登录');
  }
  if (!res.ok) throw new Error(`下载失败 HTTP ${res.status}`);
  const blob = await res.blob();
  const cd = res.headers.get('Content-Disposition') || '';
  let name = fallbackName;
  const m = /filename\*=UTF-8''([^;]+)/i.exec(cd);
  if (m) { try { name = decodeURIComponent(m[1]); } catch { /* ignore */ } }
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url; a.download = name;
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

// =====================================================================
// 灵感（inspiration，PS docs/inspiration-ps.md §6/§7）
// =====================================================================

export type InspirationStatus = 'new' | 'adopted' | 'rejected' | 'superseded';
export type InspirationRecommendedType = 'drama' | 'novel';

export interface InspirationListItem {
  id: number;
  item_date: string;
  title: string;
  logline: string;
  genre_major: string;
  genre_minor: string;
  score_total: number;
  status: InspirationStatus;
  recommended_type?: InspirationRecommendedType;
  /** W250：unchecked 不等于通过；重复项默认不在列表里 */
  originality_status?: string;
  duplicate_of_id?: number | null;
}

export interface InspirationListResp {
  items: InspirationListItem[];
  total: number;
  page: number;
  page_size: number;
}

/** W278：GET /api/inspirations/stats —— total 不含重复项；pending 待评估；adopted 已采用；duplicate_count 被合并的重复项 */
export interface InspirationStatsResp {
  total: number;
  pending: number;
  adopted: number;
  duplicate_count: number;
}

/** GET /api/inspirations/status：模块级运行/熔断状态 */
export interface InspirationStatusResp {
  enabled: boolean;
  running: boolean;
  circuit_open: boolean;
  consecutive_failures: number;
  next_run_at: string | null;
  /** 运行中的 run 摘要（stage/progress 契约字段，其余字段容忍缺失） */
  current_run: { run_id: string; stage?: string; progress?: number } | null;
}

/** POST /api/inspirations/{id}/create 成功响应（§7.8） */
export interface InspirationCreateResp {
  project_type: 'novel' | 'drama';
  project_id: string;
  redirect: string;
  /**
   * 漫剧创建的产品规则回传（W111）：画幅固定 9:16、单集时长默认/上限 120 秒。
   * 展示必须以这三个字段为准，不要读灵感卡 drama_payload 的推断值。
   * 老后端 / 幂等命中分支可能缺 duration_target_sec，调用方需能安全回退。
   */
  aspect_ratio?: string | null;
  duration_target_sec?: number | null;
  creation_notes?: string[] | null;
}

// =====================================================================
// AI 漫剧（drama，PS docs/ai-manga-ps.md §6/§7）
// =====================================================================

export type DramaStage = 'outline' | 'script' | 'assets' | 'shots' | 'tts' | 'video' | 'compose';
export type DramaProjectStatus = 'draft' | 'in_production' | 'ready' | 'exported' | 'blocked';
export type DramaEpisodeStatus =
  | 'draft' | 'scripted' | 'assets_ready' | 'shots_ready' | 'voiced'
  | 'video_ready' | 'composed' | 'exported' | 'failed'
  /* W305：质检三态里的 incomplete（缺件）——后端 qa_state.status 会透出，兜底映射必须给中文 */
  | 'incomplete';
export type DramaVideoStatus = 'pending_model' | 'partial' | 'ready' | 'skipped';
export type DramaShotStatus = 'pending' | 'ready' | 'failed' | 'stale';

/** 漫剧项目（drama_public + episodes_done） */
export interface DramaProject {
  id: string;
  title: string;
  logline: string | null;
  audience: string | null;
  genre_major: string | null;
  genre_minor: string | null;
  theme: string | null;
  hook: string | null;
  protagonist_json: string;
  style: string | null;
  episodes_target: number;
  duration_target_sec: number;
  aspect_ratio: string;
  status: DramaProjectStatus | string;
  source_inspiration_id: number | null;
  source_type?: string | null;
  narrator_voice_id: string | null;
  budget_cny: number;
  spent_cny: number;
  prompt_version?: string | null;
  created_at: string | null;
  updated_at: string | null;
  episodes_done?: number;
  /** W399/W405：项目起名槽位快照（旧项目为 null/缺省） */
  name_slots?: unknown;
  names_version?: number;
  names_skipped?: boolean;
}

/** 分卷进度（GET /api/drama/projects/{id}/volumes） */
export interface DramaVolume {
  seq: number;
  title: string;
  summary: string;
  status: string;
  episode_count: number;
  text_ready_count: number;
  media_ready_count: number;
}

/**
 * 瘦身集视图（项目详情 episodes 与分页列表共用）。
 * 【破坏性变更】不再带 script_json / scenes_json / prev_summary，
 * 需要这些字段时必须按需调用 GET /api/drama/episodes/{ep_id}。
 */
export interface DramaEpisodeBrief {
  id: string;
  idx: number;
  /** 集序号（第 N 集）；后端已交付，缺失时前端回退 idx */
  episode_number?: number | null;
  title: string;
  status: string;
  text_status?: string;
  media_status?: string;
  logline?: string | null;
  has_script?: boolean;
  /* ---- 全季总览契约字段（contracts.md §4「episode_brief 扩展契约」）----
     后端可能尚未返回：字段不存在时前端一律显示 unknown，不得用旧字段臆测。 */
  /** not_started / queued / running / ready / degraded / failed / paused */
  text_state?: string | null;
  /** not_started / assets_running / shots_running / video_running / ready / partial / failed / composed / blocked */
  media_state?: string | null;
  /** 当前执行单元；无活动为 null */
  current_stage?: string | null;
  /** 全局/卷级停点为 null；单集失败为当前 episode_id */
  stalled_at_episode?: string | null;
  /** 没有失败为 null；失败时含 phase / reason / since */
  failure?: { phase?: string | null; reason?: string | null; since?: string | null } | null;
  /**
   * W304：三态完备性（incomplete | blocked | unknown | pass）+ 缺件清单。
   * 缺件清单项：{kind, label?, expected, actual, source_of_truth, level?, message?}
   */
  qa_state?: {
    status?: string | null;
    missing_items?: Array<Record<string, any>> | null;
    report_id?: string | null;
    has_report?: boolean | null;
  } | null;
  /** running/paused/partial_failed 时必填；not_started/ready 可空 */
  cursor?: {
    phase?: string | null;
    volume_index?: number | null;
    episode_id?: string | null;
    task_id?: string | null;
    updated_at?: string | null;
  } | null;
  /** 当前 QA overall.comparable_ratio；未跑/无 eligible cue 为 null */
  comparable_ratio?: number | null;
}

export interface DramaEpisode {
  id: string;
  idx: number;
  title: string;
  status: DramaEpisodeStatus | string;
  duration_actual_sec: number | null;
  video_status: DramaVideoStatus | string;
  shots_version: number;
  error: string | null;
  synopsis: string | null;
  prev_summary: string | null;
  /** ⑤ 本集元信息（beats / atmosphere / carry_over / hook / asset_refs / _sources） */
  script_json?: Record<string, any> | null;
  /** ⑤ 分场正文（scene_no / scene_asset_id / time / characters / content） */
  scenes_json?: DramaScene[] | null;
  /**
   * W304：分镜生成时的快照（declared_shots / expected_shots）——「应有 N 镜」的真值来源。
   * 只读；缺失（旧数据）时不能凭空判「应有」。
   */
  scenes_snapshot?: { declared_shots?: number | null; expected_shots?: number | null; [k: string]: any } | null;
}

/** ⑤ 分场正文单场 */
export interface DramaScene {
  scene_no: string;
  scene_asset_id: number;
  time: string;
  characters: number[];
  content: string;
}

/** 分镜台词：speaker_asset_id=0 表示旁白 */
export interface DramaLine {
  speaker_asset_id: number;
  text: string;
  emotion?: string;
}

/** 终检单项：state 六值（present / missing / defective / unverifiable / not_applicable / legacy） */
export type DramaInspectionState =
  | 'present' | 'missing' | 'defective' | 'unverifiable' | 'not_applicable' | 'legacy';

export interface DramaInspectionItem {
  kind: string;
  label: string;
  required: boolean;
  state: DramaInspectionState | string;
  reason: string;
  message: string;
  source_of_truth: string;
  evidence: Record<string, any>;
  /** 后端可回填的下一步动作文案（当前多为空，前端按 kind 兜底） */
  action?: string;
}

/** GET /episodes/{id}/inspection（与下载闸门同源） */
export interface DramaInspection {
  episode_id: string;
  variant: 'full' | 'storyboard';
  status: 'blocked' | 'incomplete' | 'pass';
  counts: Record<string, number>;
  items: DramaInspectionItem[];
  warnings: Array<Record<string, any>>;
  /** 旧片缺 qa_report/manifest → 闸门放行，响应头标「历史未检」 */
  legacy: boolean;
  checked_at: string;
  checker_version?: string;
  storage?: string;
  audio_mode?: string;
}

export interface DramaShot {
  id: number;
  idx: number;
  /** 所属分场场号（如 1-1），可空 */
  scene_no?: string | null;
  /**
   * prompt 三段容器（后端 `_shot_public` 契约）：`prompt_json`，键为
   * `{style_lock, content_cn, negative}`；现阶段为空占位，阶段 2 才填值。
   * 旧容器 `prompt`（键含 `content`）仍兼容，解析顺序见 lib/drama.resolvePromptView。
   */
  prompt_json?: {
    style_lock?: string | null;
    content_cn?: string | null;
    negative?: string | null;
    /** 后端暂无此键；保留为可空扩展位 */
    content_en?: string | null;
  } | null;
  /** 旧容器（兼容） */
  prompt?: {
    style_lock?: string | null;
    content?: string | null;
    content_en?: string | null;
    negative?: string | null;
  } | null;
  style_lock?: string | null;
  content?: string | null;
  /** 中文段的顶层别名（与 prompt_json.content_cn 同义） */
  content_cn?: string | null;
  content_en?: string | null;
  negative?: string | null;
  /** 现有出图 prompt（DB 已有字段；当前接口未返回时为 undefined） */
  image_prompt?: string | null;
  /**
   * 镜头语言（W86 / W123，`_shot_public` 已返回）：
   *   shot_size  景别，5 档中文枚举（特写/近景/中景/全景/远景）
   *   staging    站位 JSON 投影 {mode, focusAssetId, participants[], continuity}
   *   eyeline    视线 JSON 投影 {mode, direction, cameraContact, cameraPerspective, ...}
   * 老数据可能为 {} 或空串，渲染期按「未知」处理，不编造默认值。
   */
  shot_size?: string | null;
  staging?: Record<string, any> | null;
  eyeline?: Record<string, any> | null;
  scene_desc: string;
  asset_ids: number[];
  scene_asset_id: number | null;
  emotion: string | null;
  camera_move: string | null;
  duration_sec: number;
  lines: DramaLine[];
  image_path: string | null;
  image_status: DramaShotStatus | string;
  image_seed: number | null;
  audio_path: string | null;
  audio_status: DramaShotStatus | string;
  video_path: string | null;
  video_status: string;
  video_task_id: string | null;
  error: string | null;
}

/** PATCH /api/drama/episodes/{ep_id}/shots 的镜头入参（id 为空表示新增镜） */
export interface DramaShotInput {
  id: number | null;
  idx: number;
  scene_desc: string;
  lines: DramaLine[];
  emotion: string;
  camera_move: string;
  duration_sec: number;
  asset_ids: number[];
  scene_asset_id: number | null;
}

export interface DramaEpisodeDetail extends DramaEpisode {
  shots: DramaShot[];
}

export interface DramaAsset {
  id: number;
  kind: 'character' | 'scene' | 'prop' | string;
  name: string;
  gender: string | null;
  /** 角色 role_type / 场景 scene_type / 道具 prop_type（按 kind 解释） */
  role_type?: string | null;
  drama_function?: string | null;
  /** 出图文字锚（desc_json.locked_prompt）；profile_json 是完整设定的权威来源 */
  desc_json: Record<string, any>;
  /** 五层结构化设定 + `_sources`（字段来源）+ `_locked_by_user`（用户编辑锁定） */
  profile_json?: Record<string, any>;
  voice_id: string | null;
  first_episode?: number | null;
  key_episodes?: number[];
  image_path: string | null;
  image_seed: number | null;
  status: string;
  /** W210 加法字段：每个 state_key 的当前版本 + 默认状态 id */
  default_state_id?: number | null;
  states?: {
    id: number; state_key: string; label: string; version: number;
    image_path: string | null; image_status: string;
  }[];
}

/** GET /api/drama/voices 的单个音色（字段以后端实际返回为准） */
export interface DramaVoiceOption {
  id: string;
  name: string;
  gender: string | null;
}

export interface DramaQueueEntry {
  task_id: string;
  stage: DramaStage | string;
  status: string;
  episode_id: string | null;
}

export interface DramaProjectDetail extends DramaProject {
  /** ① 故事大纲（含 `_sources`）；null = 尚未生成 outline */
  outline_json?: Record<string, any> | null;
  /** 瘦身集列表：只含 id/idx/title/status/text_status/media_status */
  episodes: DramaEpisodeBrief[];
  assets: DramaAsset[];
  episodes_done: number;
  queue: DramaQueueEntry[];
}

export interface DramaListResp {
  items: DramaProject[];
  total: number;
  page: number;
  page_size: number;
}

/** GET /api/drama/status：决定横幅与「待配置视频模型」徽标 */
export interface DramaStatusResp {
  enabled: boolean;
  video_active: boolean;
  image_active: boolean;
  queued: number;
  running: any;
}

export interface DramaTask {
  task_id: string;
  drama_id: string;
  episode_id: string | null;
  stage: DramaStage | string;
  status: string;
  cost_cny: number;
  error: string | null;
  progress: Record<string, any>;
  started_at: string | null;
  finished_at: string | null;
  created_at: string | null;
}

export interface DramaTaskListResp {
  items: DramaTask[];
  total: number;
  page: number;
  page_size: number;
}

export interface DramaUsageItem {
  stage: DramaStage | string;
  calls: number;
  chars: number;
  cost_cny: number;
  estimated: boolean;
}
