// 灵感占位符（W398 后端契约）的纯展示/交互逻辑。
// 契约（verify/insp-placeholders/report.md §2）：
//   - 占位符 `{{KINDn}}`，KIND ∈ P|SECT|ORG|PET|BEAST|PLACE|SKILL|ITEM|TITLE|WORK，n ∈ 1..99
//   - 详情接口 GET /api/inspirations/{id} 追加 `name_slots`（数组 / 旧行 null）与 `name_warnings`（字符串数组）
//   - 台账 GET /api/naming/ledger?owner_type=inspiration&owner_id=<id> → {items:[{slot,name,locked,...}]}
//   - 台账 PUT /api/naming/ledger/{owner_type}/{owner_id}，body 必须带 slot/kind/action（见 naming_routes.py）
// 本文件不碰网络 / 不碰 DOM 状态；tests/inspiration-placeholders-w400.test.mjs 镜像。

export type PlaceholderKind =
  | 'P' | 'SECT' | 'ORG' | 'PET' | 'BEAST' | 'PLACE' | 'SKILL' | 'ITEM' | 'TITLE' | 'WORK';

export interface NameSlotSpec {
  slot: string;
  kind?: string;
  role?: string;
  gender?: string | null;
  era?: string | null;
  tone?: unknown;
  count?: number;
  [k: string]: unknown;
}

export interface NameLedgerEntry {
  id?: number;
  slot: string;
  kind?: string;
  name?: string | null;
  pinyin?: string | null;
  tone?: string[];
  tags?: string[];
  source?: string;
  locked?: boolean;
  superseded?: boolean;
  seed?: number | string | null;
  naming_version?: string | null;
  updated_at?: string | null;
  [k: string]: unknown;
}

export type LedgerMap = Record<string, NameLedgerEntry>;

export interface NamingLedgerResp {
  owner_type?: string;
  owner_id?: string;
  items?: NameLedgerEntry[];
}

export interface NamingLedgerPutResp {
  entry?: NameLedgerEntry;
  created?: boolean;
  changed?: boolean;
}

const KIND_SOURCE = 'P|SECT|ORG|PET|BEAST|PLACE|SKILL|ITEM|TITLE|WORK';
const PLACEHOLDER_SOURCE = `\\{\\{(${KIND_SOURCE})([1-9][0-9]?)\\}\\}`;

/** 合法占位符（非 global，避免 lastIndex 状态；需要遍历时在函数内新建 global） */
export const PLACEHOLDER_RE = new RegExp(PLACEHOLDER_SOURCE);

/** 槽位名本身（P1/SECT2），与 placeholders.SLOT_NAME_RE 同口径 */
export const SLOT_NAME_RE = new RegExp(`^(${KIND_SOURCE})([1-9][0-9]?)$`);

/** W398 ROLE_LABELS 同口径（10 类 role 中文） */
export const ROLE_LABELS: Record<string, string> = {
  protagonist: '主角',
  antagonist: '反派',
  supporting: '配角',
  functional: '功能角色',
  protagonist_faction: '主角阵营',
  antagonist_faction: '反派阵营',
  neutral_faction: '中立势力',
  protagonist_org: '主角组织',
  antagonist_org: '反派组织',
  neutral_org: '中立组织',
  companion: '伙伴宠物',
  mascot: '萌宠',
  antagonist_pet: '敌方灵宠',
  ally: '友方妖兽',
  enemy: '敌对妖兽',
  mount: '坐骑',
  monster: '凶兽',
  core_scene: '核心场景',
  recurring_scene: '常驻场景',
  backdrop: '背景地点',
  protagonist_skill: '主角功法',
  antagonist_skill: '反派功法',
  support_skill: '辅助功法',
  key_item: '关键道具',
  clue_item: '线索道具',
  macguffin: '核心宝物',
  protagonist_title: '主角称号',
  antagonist_title: '反派称号',
  honorific: '尊称',
  core_work: '核心作品',
  referenced_work: '引用作品',
};

export const KIND_LABELS: Record<string, string> = {
  P: '人名', SECT: '宗门/门派', ORG: '组织/公司', PET: '宠物',
  BEAST: '妖兽/怪兽', PLACE: '地名', SKILL: '功法/技能',
  ITEM: '法宝/道具', TITLE: '称号', WORK: '书名/剧名',
};

/** 槽位枚举 → 起名 API 的中文筛选值（与 W398 GENDER_TO_FILTER / ERA_TO_FILTER 对齐） */
export const SLOT_GENDER_TO_FILTER: Record<string, string> = { male: '男', female: '女', unknown: '中性' };
export const SLOT_ERA_TO_FILTER: Record<string, string> = { modern: '现代', ancient: '古风', xianxia: '古风' };

export const SLOT_PENDING_PREFIX = '待命名';

/** 候选生成数量（工单要求 8–10；固定 8，弹层两列 4 行） */
export const NAMING_SLOT_CANDIDATE_COUNT = 8;

export function slotKindOf(spec: NameSlotSpec | null | undefined): PlaceholderKind | '' {
  const k = String(spec?.kind ?? '').trim().toUpperCase();
  if (k in KIND_LABELS) return k as PlaceholderKind;
  const slot = String(spec?.slot ?? '').trim();
  const m = SLOT_NAME_RE.exec(slot);
  return m ? (m[1] as PlaceholderKind) : '';
}

/** name_slots：null/undefined（旧条目，跳过占位符）→ null；数组 → 清洗后的数组；坏 JSON/非数组 → null（不崩） */
export function normalizeNameSlots(raw: unknown): NameSlotSpec[] | null {
  if (raw == null) return null;
  let val: unknown = raw;
  if (typeof raw === 'string') {
    const t = raw.trim();
    if (!t) return null;
    try { val = JSON.parse(t); } catch { return null; }
  }
  if (!Array.isArray(val)) return null;
  const out: NameSlotSpec[] = [];
  for (const x of val) {
    if (!x || typeof x !== 'object' || Array.isArray(x)) continue;
    const rec = x as Record<string, unknown>;
    const slot = typeof rec.slot === 'string' ? rec.slot.trim() : '';
    if (!slot) continue;
    out.push({ ...rec, slot } as NameSlotSpec);
  }
  return out;
}

export function nameSlotMap(slots: NameSlotSpec[] | null | undefined): Map<string, NameSlotSpec> {
  const map = new Map<string, NameSlotSpec>();
  for (const s of Array.isArray(slots) ? slots : []) {
    if (s && typeof s.slot === 'string' && s.slot) map.set(s.slot, s);
  }
  return map;
}

export function slotToneList(spec: NameSlotSpec | null | undefined): string[] {
  const tone = spec?.tone;
  const arr = Array.isArray(tone) ? tone : (typeof tone === 'string' ? [tone] : []);
  const out: string[] = [];
  for (const t of arr) {
    const s = String(t ?? '').trim();
    if (s && !out.includes(s)) out.push(s);
  }
  return out;
}

/** 槽位 gender（male/female/unknown 或中文旧值）→ 中文；未知非空值原样，空返回空串 */
export function slotGenderLabel(v: unknown): string {
  const s = String(v ?? '').trim();
  if (!s) return '';
  const low = s.toLowerCase();
  if (low === 'male') return '男';
  if (low === 'female') return '女';
  if (low === 'unknown') return '中性';
  return s;
}

/** 槽位 era（modern/ancient/xianxia 或中文旧值）→ 中文（ancient/xianxia 都是 古风）；未知原样 */
export function slotEraLabel(v: unknown): string {
  const s = String(v ?? '').trim();
  if (!s) return '';
  const low = s.toLowerCase();
  if (low === 'modern') return '现代';
  if (low === 'ancient' || low === 'xianxia') return '古风';
  return s;
}

export function slotRoleLabel(spec: NameSlotSpec | null | undefined): string {
  const role = String(spec?.role ?? '').trim();
  if (role && ROLE_LABELS[role]) return ROLE_LABELS[role];
  const kind = slotKindOf(spec);
  if (kind && KIND_LABELS[kind]) return KIND_LABELS[kind];
  return String(spec?.slot ?? '').trim() || '未命名';
}

/** 未解析 chip 的语义标签：role 中文 + gender/era 中文（如 主角·女·古风）；未知/旧值不崩 */
export function slotChipLabel(spec: NameSlotSpec | null | undefined): string {
  const parts = [slotRoleLabel(spec)];
  const gender = slotGenderLabel(spec?.gender);
  const era = slotEraLabel(spec?.era);
  if (gender) parts.push(gender);
  if (era) parts.push(era);
  return parts.join('·');
}

/** 预填 / 语义占位文本（与后端 slot_label 同口径）：待命名·主角（女·古风） */
export function slotPendingLabel(spec: NameSlotSpec | null | undefined): string {
  const role = slotRoleLabel(spec);
  const bits: string[] = [];
  const gender = slotGenderLabel(spec?.gender);
  const era = slotEraLabel(spec?.era);
  if (gender) bits.push(gender);
  if (era) bits.push(era);
  return `${SLOT_PENDING_PREFIX}·${role}${bits.length ? `（${bits.join('·')}）` : ''}`;
}

/** chip tooltip：槽位 + 类型/角色/性别/年代/气质/数量要求 */
export function slotRequirementText(spec: NameSlotSpec | null | undefined): string {
  const slot = String(spec?.slot ?? '').trim() || '?';
  const kind = slotKindOf(spec);
  const parts = [`槽位 ${slot}`];
  if (kind) parts.push(`类型 ${KIND_LABELS[kind] || kind}`);
  const role = String(spec?.role ?? '').trim();
  if (role) parts.push(`角色 ${ROLE_LABELS[role] || role}`);
  const gender = slotGenderLabel(spec?.gender);
  if (gender) parts.push(`性别 ${gender}`);
  const era = slotEraLabel(spec?.era);
  if (era) parts.push(`年代 ${era}`);
  const tones = slotToneList(spec);
  if (tones.length) parts.push(`气质 ${tones.join('、')}`);
  const count = Number(spec?.count);
  if (Number.isFinite(count) && count > 0) parts.push(`数量 ${count}`);
  return parts.join(' · ');
}

export type TextSegment =
  | { type: 'text'; text: string }
  | { type: 'slot'; raw: string; slot: string; kind: PlaceholderKind; spec: NameSlotSpec | null };

/** 把文本切成普通文本 / 占位符片段（供 React 渲染 chip）；spec 未声明时为 null */
export function splitPlaceholderText(text: unknown, slots?: NameSlotSpec[] | null): TextSegment[] {
  const raw = String(text ?? '');
  if (!raw) return [];
  const map = nameSlotMap(slots);
  const out: TextSegment[] = [];
  const re = new RegExp(PLACEHOLDER_SOURCE, 'g');
  let last = 0;
  let m: RegExpExecArray | null;
  while ((m = re.exec(raw)) !== null) {
    if (m.index > last) out.push({ type: 'text', text: raw.slice(last, m.index) });
    const kind = m[1] as PlaceholderKind;
    const slot = `${m[1]}${m[2]}`;
    out.push({ type: 'slot', raw: m[0], slot, kind, spec: map.get(slot) || null });
    last = m.index + m[0].length;
  }
  if (last < raw.length) out.push({ type: 'text', text: raw.slice(last) });
  return out;
}

/** 文本里出现的合法占位符 slot（按出现顺序、去重） */
export function findPlaceholderSlots(text: unknown): string[] {
  const raw = String(text ?? '');
  if (!raw) return [];
  const out: string[] = [];
  const re = new RegExp(PLACEHOLDER_SOURCE, 'g');
  let m: RegExpExecArray | null;
  while ((m = re.exec(raw)) !== null) {
    const slot = `${m[1]}${m[2]}`;
    if (!out.includes(slot)) out.push(slot);
  }
  return out;
}

/** 递归收集任意 JSON 文本里的占位符 slot（跳过 name_slots 键），去重 */
export function collectPlaceholderSlots(value: unknown, out: string[] = []): string[] {
  if (value == null) return out;
  if (typeof value === 'string') {
    for (const s of findPlaceholderSlots(value)) if (!out.includes(s)) out.push(s);
    return out;
  }
  if (Array.isArray(value)) {
    for (const v of value) collectPlaceholderSlots(v, out);
    return out;
  }
  if (typeof value === 'object') {
    for (const [k, v] of Object.entries(value as Record<string, unknown>)) {
      if (k === 'name_slots') continue;
      collectPlaceholderSlots(v, out);
    }
  }
  return out;
}

/** 台账 items → 活跃 slot map（忽略 superseded；同 slot 以靠后的为准；脏项忽略） */
export function mergeLedgerEntries(items: unknown): LedgerMap {
  const out: LedgerMap = {};
  if (!Array.isArray(items)) return out;
  for (const x of items) {
    if (!x || typeof x !== 'object') continue;
    const entry = x as NameLedgerEntry;
    if (typeof entry.slot !== 'string' || !entry.slot.trim()) continue;
    if (entry.superseded === true) continue;
    out[entry.slot.trim()] = { ...entry, slot: entry.slot.trim() };
  }
  return out;
}

/** PUT 响应的 entry 合并进本地 map（superseded=true 则移除；脏响应原样返回） */
export function upsertLedgerEntry(map: LedgerMap, entry: unknown): LedgerMap {
  if (!entry || typeof entry !== 'object') return map;
  const e = entry as NameLedgerEntry;
  const slot = typeof e.slot === 'string' ? e.slot.trim() : '';
  if (!slot) return map;
  const next: LedgerMap = { ...map };
  if (e.superseded === true) delete next[slot];
  else next[slot] = { ...e, slot };
  return next;
}

/** 台账 map → slot→实名（只取非空 name，trim） */
export function resolvedNamesFromLedger(map: LedgerMap | null | undefined): Record<string, string> {
  const out: Record<string, string> = {};
  for (const [slot, entry] of Object.entries(map || {})) {
    const name = String(entry?.name ?? '').trim();
    if (name) out[slot] = name;
  }
  return out;
}

/** 占位符替换：resolved 用实名；其余保留原始占位符（复制为成稿 / 占位符） */
export function resolvePlaceholderText(text: unknown, names: Record<string, string> | null | undefined): string {
  return String(text ?? '').replace(new RegExp(PLACEHOLDER_SOURCE, 'g'), (raw: string, kind: string, num: string) => {
    const slot = `${kind}${num}`;
    const name = String(names?.[slot] ?? '').trim();
    return name || raw;
  });
}

/**
 * 预填安全文本：已解析→实名；未解析→语义标签（待命名·主角（女·古风）），绝不留 `{{...}}`。
 * 旧条目（slots == null）原样返回（旧文本不含占位符，不追溯）。
 */
export function prefillSafeText(
  text: unknown,
  slots: NameSlotSpec[] | null | undefined,
  ledgerMap: LedgerMap | null | undefined,
): string {
  const raw = String(text ?? '');
  if (!raw) return '';
  if (slots == null) return raw;
  const map = nameSlotMap(slots);
  const names = resolvedNamesFromLedger(ledgerMap);
  return raw.replace(new RegExp(PLACEHOLDER_SOURCE, 'g'), (tok: string, kind: string, num: string) => {
    const slot = `${kind}${num}`;
    const name = String(names[slot] ?? '').trim();
    if (name) return name;
    const spec = map.get(slot) || ({ slot, kind } as NameSlotSpec);
    return slotPendingLabel(spec);
  });
}

export interface SlotGenerateOptions {
  count?: number;
  exclude?: string[];
  seed?: number | string;
  /** 当前 kind 的 tone 词表（来自 /api/naming/kinds 的 filter_options.tone）；用于从槽位 tone 数组里挑合法值 */
  toneVocab?: string[];
}

/** 槽位 tone 数组 → API 接受的单个字符串（后端 GenerateReq.tone 是 str，不是数组） */
export function pickSlotTone(spec: NameSlotSpec | null | undefined, toneVocab?: string[]): string {
  const tones = slotToneList(spec);
  if (!tones.length) return '';
  const vocab = Array.isArray(toneVocab) ? toneVocab.map(x => String(x).trim()).filter(Boolean) : [];
  if (vocab.length) return tones.find(t => vocab.includes(t)) || '';
  return tones[0];
}

/**
 * 槽位规格 → POST /api/naming/generate body。
 * - count 固定落在 8–10（默认 8）；
 * - gender：male→男 / female→女 / unknown→中性；era：modern→现代 / ancient/xianxia→古风；
 * - tone：规格数组里第一个属于该 kind 词表的值；词表未知时取第一个；都不匹配时不传（避免 400）；
 * - exclude 去重去空，空则不传；seed 按后端 schema（number|string）可选。
 */
export function slotToGenerateBody(spec: NameSlotSpec, opts: SlotGenerateOptions = {}): Record<string, unknown> {
  const kind = slotKindOf(spec);
  const requested = Number(opts.count);
  const count = Number.isFinite(requested) ? Math.min(10, Math.max(8, Math.trunc(requested))) : NAMING_SLOT_CANDIDATE_COUNT;
  const body: Record<string, unknown> = { kind, count };
  const gender = SLOT_GENDER_TO_FILTER[String(spec?.gender ?? '').trim()];
  if (gender) body.gender = gender;
  const era = SLOT_ERA_TO_FILTER[String(spec?.era ?? '').trim()];
  if (era) body.era = era;
  const tone = pickSlotTone(spec, opts.toneVocab);
  if (tone) body.tone = tone;
  const exclude: string[] = [];
  for (const x of Array.isArray(opts.exclude) ? opts.exclude : []) {
    const s = String(x ?? '').trim();
    if (s && !exclude.includes(s)) exclude.push(s);
  }
  if (exclude.length) body.exclude = exclude;
  if (typeof opts.seed === 'number' && Number.isFinite(opts.seed)) body.seed = opts.seed;
  else if (typeof opts.seed === 'string' && opts.seed.trim()) body.seed = opts.seed.trim();
  return body;
}

/** 台账 PUT（write）：slot/kind/action 必须带；名字/来源/标签/seed 按后端 LedgerWriteReq 字段来 */
export function slotWriteBody(
  spec: NameSlotSpec,
  name: string,
  opts: { source?: string; tone?: string[]; tags?: string[]; seed?: number | string | null; naming_version?: string | null } = {},
): Record<string, unknown> {
  const body: Record<string, unknown> = {
    action: 'write',
    slot: String(spec?.slot ?? '').trim(),
    kind: slotKindOf(spec),
    name: String(name ?? '').trim(),
    source: opts.source || 'manual',
    tone: Array.isArray(opts.tone) ? opts.tone.map(x => String(x)) : [],
    tags: Array.isArray(opts.tags) ? opts.tags.map(x => String(x)) : [],
  };
  // 台账写入的 seed 是 int|None（与 generate 的 int|str 不同）；非数字不发送
  if (typeof opts.seed === 'number' && Number.isFinite(opts.seed)) body.seed = Math.trunc(opts.seed);
  if (opts.naming_version) body.naming_version = String(opts.naming_version);
  return body;
}

/** 台账 PUT（lock/unlock）：后端 LedgerWriteReq 仍要求 kind，必须一起发 */
export function slotLockBody(spec: NameSlotSpec, locked: boolean): Record<string, unknown> {
  return {
    action: locked ? 'lock' : 'unlock',
    slot: String(spec?.slot ?? '').trim(),
    kind: slotKindOf(spec),
  };
}

/* ------------------------------ 复制 / 预填文本 ------------------------------ */

function asObj(v: unknown): Record<string, any> {
  if (v == null) return {};
  if (typeof v === 'object' && !Array.isArray(v)) return v as Record<string, any>;
  if (typeof v === 'string') {
    const t = v.trim();
    if (!t) return {};
    try {
      const p = JSON.parse(t);
      return p && typeof p === 'object' && !Array.isArray(p) ? p : {};
    } catch { return {}; }
  }
  return {};
}

function textOfValue(v: unknown): string {
  if (v == null) return '';
  if (typeof v === 'string') return v;
  if (typeof v === 'number' || typeof v === 'boolean') return String(v);
  try { return JSON.stringify(v, null, 2); } catch { return String(v); }
}

const PROTAGONIST_LABELS: Record<string, string> = {
  identity: '身份', desire: '欲望', obstacle: '阻碍', golden_finger: '金手指',
};

export interface InspirationCopySection { label: string; text: string }

/**
 * 「复制为成稿 / 占位符」的内容组装：只取灵感卡上展示的文本字段，按区块拼成纯文本。
 * 标题按工作标题原样输出（W398：title 零占位符）。
 */
export function buildInspirationCopySections(item: any): InspirationCopySection[] {
  const it = asObj(item);
  const protagonist = asObj(it.protagonist_json ?? it.protagonist);
  const novel = asObj(it.novel_payload_json ?? it.novel_payload);
  const drama = asObj(it.drama_payload_json ?? it.drama_payload);
  const sections: InspirationCopySection[] = [];
  const add = (label: string, value: unknown) => {
    const text = textOfValue(value).trim();
    if (text) sections.push({ label, text });
  };
  add('工作标题', it.title);
  add('一句话卖点', it.logline);
  add('主题', it.theme);
  add('核心钩子', it.hook);
  const pLines: string[] = [];
  for (const [k, v] of Object.entries(protagonist)) {
    const text = textOfValue(v).trim();
    if (text) pLines.push(`${PROTAGONIST_LABELS[k] || k}：${text}`);
  }
  if (pLines.length) sections.push({ label: '主角设定', text: pLines.join('\n') });
  add('节奏', it.rhythm);
  add('平台建议', it.platform_advice);
  add('变现建议', it.monetization_advice);

  const novelKnown = ['audience', 'genre', 'subgenre', 'theme', 'notes', 'target_chapters', 'words_per_chapter'];
  add('主题正文', novel.theme);
  add('补充意见', novel.notes);
  for (const [k, v] of Object.entries(novel)) {
    if (novelKnown.includes(k) || k === 'source_ids' || v == null || v === '') continue;
    add(k, v);
  }
  const dramaKnown = ['style', 'episodes_target', 'duration_target_sec', 'aspect_ratio', 'visual_refs'];
  add('视觉参考', drama.visual_refs);
  for (const [k, v] of Object.entries(drama)) {
    if (dramaKnown.includes(k) || k === 'source_ids' || v == null || v === '') continue;
    add(k, v);
  }
  return sections;
}

/**
 * 复制文本：
 * - mode='resolved'（复制为成稿）：已解析→实名，未解析保留原始 `{{SLOT}}`；
 * - mode='raw'（复制为占位符）：全部原样，保留 `{{SLOT}}`。
 */
export function buildInspirationCopyText(
  item: any,
  mode: 'resolved' | 'raw',
  ledgerMap?: LedgerMap | null,
): string {
  const names = resolvedNamesFromLedger(ledgerMap);
  return buildInspirationCopySections(item).map(s => {
    const text = mode === 'resolved' ? resolvePlaceholderText(s.text, names) : s.text;
    return `${s.label}：\n${text}`;
  }).join('\n\n');
}

/** 灵感卡所有展示文本里引用的占位符 slot（按 payload 字段递归收集） */
export function inspirationPlaceholderSlots(item: any): string[] {
  const it = asObj(item);
  return collectPlaceholderSlots({
    title: it.title,
    logline: it.logline,
    theme: it.theme,
    hook: it.hook,
    rhythm: it.rhythm,
    platform_advice: it.platform_advice,
    monetization_advice: it.monetization_advice,
    protagonist_json: asObj(it.protagonist_json ?? it.protagonist),
    novel_payload: asObj(it.novel_payload_json ?? it.novel_payload),
    drama_payload: asObj(it.drama_payload_json ?? it.drama_payload),
  });
}

/** 未命名（ledger 里没有非空 name）的 slot 列表（去重、按出现顺序） */
export function unresolvedSlotsInItem(item: any, ledgerMap?: LedgerMap | null): string[] {
  const names = resolvedNamesFromLedger(ledgerMap);
  return inspirationPlaceholderSlots(item).filter(slot => !names[slot]);
}

/* ---------------------- W427：编辑弹窗占位符保护 ---------------------- */

const ANY_BRACE_SOURCE = '\\{\\{[^{}\\n]*\\}\\}';

/**
 * 与后端 `placeholders.find_bad_placeholders` 同口径：
 * 返回不合法的 `{{...}}` 原样片段；若去掉所有 `{{...}}` 后仍残留孤立的 `{{` / `}}`，
 * 追加 `'halves:{{/}}'` 标记（表示花括号不成对）。
 */
export function findBadPlaceholders(text: unknown): string[] {
  const raw = String(text ?? '');
  if (!raw) return [];
  const goodSpans: Array<[number, number]> = [];
  const goodRe = new RegExp(PLACEHOLDER_SOURCE, 'g');
  let gm: RegExpExecArray | null;
  while ((gm = goodRe.exec(raw)) !== null) goodSpans.push([gm.index, gm.index + gm[0].length]);
  const bad: string[] = [];
  const anyRe = new RegExp(ANY_BRACE_SOURCE, 'g');
  let am: RegExpExecArray | null;
  while ((am = anyRe.exec(raw)) !== null) {
    const start = am.index;
    const end = start + am[0].length;
    if (goodSpans.some(([s, e]) => s <= start && end <= e)) continue;
    bad.push(am[0]);
  }
  const stripped = raw.replace(new RegExp(ANY_BRACE_SOURCE, 'g'), '');
  if (stripped.includes('{{') || stripped.includes('}}')) bad.push('halves:{{/}}');
  return bad;
}

export interface PlaceholderFieldScanOptions {
  /** 槽位清单（name_slots 的 slot）；null/undefined 表示不检查「未声明」 */
  declaredSlots?: Iterable<string> | null;
  /** 工作标题：W398 约定零占位符（后端 validate_payload(check_title=True) 同口径） */
  forbidPlaceholders?: boolean;
}

/**
 * W427 保存前字段级语法校验（前端兜底，镜像后端 W402）：
 * - `{{`/`}}` 不成对、`{{...}}` 无法解析为合法 `{{KINDn}}`；
 * - 合法占位符但未在 name_slots 声明（declaredSlots 非 null 时）；
 * - 工作标题不得含占位符。
 * 返回中文错误消息数组（为空即通过）。
 */
export function scanPlaceholderField(text: unknown, opts: PlaceholderFieldScanOptions = {}): string[] {
  const raw = String(text ?? '');
  if (!raw) return [];
  const out: string[] = [];
  const add = (msg: string) => { if (!out.includes(msg)) out.push(msg); };
  for (const bad of findBadPlaceholders(raw)) {
    if (bad === 'halves:{{/}}') {
      add('花括号不成对：存在多余的 {{ 或 }}，占位符须完整写成 {{KINDn}}（如 {{P1}}）');
    } else {
      add(`占位符「${bad}」无法解析：应为 {{KINDn}}（如 {{P1}}、{{SECT1}}），KIND 须为大写、序号 1–99；不需要请直接删除`);
    }
  }
  const tokens = findPlaceholderSlots(raw);
  if (opts.declaredSlots != null) {
    const declared = new Set<string>();
    for (const s of opts.declaredSlots) declared.add(String(s));
    for (const slot of tokens) {
      if (!declared.has(slot)) add(`占位符 {{${slot}}} 未在槽位清单中声明，请从文本中删除或恢复原有占位符`);
    }
  }
  if (opts.forbidPlaceholders && tokens.length) {
    add(`工作标题不能包含占位符（${tokens.map(t => `{{${t}}}`).join('、')}），请删除或移到正文`);
  }
  return out;
}

export interface NestedTextValue {
  label: string;
  value: string;
}

/** 递归展开 JSON 里的字符串值（跳过 name_slots 键，与后端 iter_text_values 同口径） */
export function collectNestedTextValues(
  value: unknown,
  prefix = '',
  out: NestedTextValue[] = [],
): NestedTextValue[] {
  if (value == null) return out;
  if (typeof value === 'string') {
    out.push({ label: prefix, value });
    return out;
  }
  if (Array.isArray(value)) {
    value.forEach((v, i) => collectNestedTextValues(v, `${prefix}[${i}]`, out));
    return out;
  }
  if (typeof value === 'object') {
    for (const [k, v] of Object.entries(value as Record<string, unknown>)) {
      if (k === 'name_slots') continue;
      collectNestedTextValues(v, prefix ? `${prefix}.${k}` : k, out);
    }
  }
  return out;
}

/** 弹窗内的槽位可读标签：已定名→「已定名：张三」；否则复用 slotPendingLabel（待命名·主角（女·古风）） */
export function slotEditLabel(spec: NameSlotSpec | null | undefined, ledgerMap?: LedgerMap | null): string {
  const slot = String(spec?.slot ?? '').trim();
  const name = slot ? String(resolvedNamesFromLedger(ledgerMap)[slot] ?? '').trim() : '';
  return name ? `已定名：${name}` : slotPendingLabel(spec);
}

export interface PlaceholderGuideItem {
  slot: string;
  token: string;
  spec: NameSlotSpec;
  label: string;
  resolvedName: string | null;
  fields: string[];
  tooltip: string;
}

export interface GuideFieldInput {
  label: string;
  value: unknown;
}

/**
 * 收集当前编辑内容里出现的合法占位符（跨字段），按首次出现顺序去重：
 * 每项带 token、可读标签（台账已定名优先，否则 slotPendingLabel）与出现字段。
 */
export function collectPlaceholderGuide(
  fields: GuideFieldInput[],
  slots?: NameSlotSpec[] | null,
  ledgerMap?: LedgerMap | null,
): PlaceholderGuideItem[] {
  const map = nameSlotMap(slots);
  const names = resolvedNamesFromLedger(ledgerMap);
  const order: string[] = [];
  const fieldsBySlot = new Map<string, string[]>();
  for (const f of fields) {
    for (const t of collectNestedTextValues(f.value)) {
      for (const slot of findPlaceholderSlots(t.value)) {
        if (!fieldsBySlot.has(slot)) {
          fieldsBySlot.set(slot, []);
          order.push(slot);
        }
        const label = t.label ? `${f.label}·${t.label}` : f.label;
        const arr = fieldsBySlot.get(slot)!;
        if (!arr.includes(label)) arr.push(label);
      }
    }
  }
  return order.map(slot => {
    const spec: NameSlotSpec = map.get(slot) || { slot, kind: slot.replace(/[0-9]+$/, '') };
    const name = String(names[slot] ?? '').trim();
    return {
      slot,
      token: `{{${slot}}}`,
      spec,
      label: slotEditLabel(spec, ledgerMap),
      resolvedName: name || null,
      fields: fieldsBySlot.get(slot) || [],
      tooltip: slotRequirementText(spec),
    };
  });
}

/** 把一组 slot 转成 token + 可读标签（用于删除占位符的确认提示） */
export function describePlaceholderSlots(
  slotNames: Iterable<string>,
  slots?: NameSlotSpec[] | null,
  ledgerMap?: LedgerMap | null,
): Array<{ slot: string; token: string; label: string }> {
  const map = nameSlotMap(slots);
  const out: Array<{ slot: string; token: string; label: string }> = [];
  const seen = new Set<string>();
  for (const raw of slotNames) {
    const slot = String(raw ?? '').trim();
    if (!slot || seen.has(slot)) continue;
    seen.add(slot);
    const spec: NameSlotSpec = map.get(slot) || { slot, kind: slot.replace(/[0-9]+$/, '') };
    out.push({ slot, token: `{{${slot}}}`, label: slotEditLabel(spec, ledgerMap) });
  }
  return out;
}

/**
 * 删除占位符检测（W427）：
 * - 旧条目 name_slots=null → 恒空（不追溯旧文本）；
 * - 原本被正文引用且在 name_slots 声明的 slot，若当前提交文本里已不再引用 → 返回（按原顺序）。
 * 未提到内容的槽位原本就会被后端自动裁掉，不在这里算「删除」。
 */
export function removedPlaceholderSlots(
  originalItem: any,
  currentReferenced: Iterable<string>,
): string[] {
  const slots = normalizeNameSlots(originalItem?.name_slots);
  if (slots == null) return [];
  const declared = new Set(slots.map(s => s.slot));
  const before = inspirationPlaceholderSlots(originalItem).filter(s => declared.has(s));
  const now = new Set<string>();
  for (const s of currentReferenced) now.add(String(s));
  return before.filter(s => !now.has(s));
}
