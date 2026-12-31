'use client';

import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode, type RefObject } from 'react';
import { createPortal } from 'react-dom';
import { api, errToLog, InspirationCreateValidationError } from '@/lib/api';
import { formatDateTime } from '@/lib/time';
import { copyToClipboard } from '@/lib/naming';
import {
  buildInspirationCopyText, collectNestedTextValues, collectPlaceholderGuide,
  describePlaceholderSlots, inspirationPlaceholderSlots, mergeLedgerEntries,
  normalizeNameSlots, prefillSafeText, removedPlaceholderSlots, scanPlaceholderField,
  unresolvedSlotsInItem, upsertLedgerEntry,
  type LedgerMap, type NameLedgerEntry, type NameSlotSpec,
} from '@/lib/placeholder';
import {
  DRAMA_PAYLOAD_PUBLIC_FIELDS, INSPIRATION_STATUS, NOVEL_PAYLOAD_PUBLIC_FIELDS,
  audienceLabel, blueOcean, collectInferenceNotes, credibilityMeta, normalizeStoryArc,
  parseInferenceNotes, payloadExtraRows, stageLabel, storyArcHasContent, storyArcRangeLabel,
  toneChipStyle, triggerLabel,
  type InspirationPayloadField, type InspirationStoryArcField, type NormalizedStoryArc,
  type NormalizedStoryArcStage,
} from '@/lib/inspiration';
import { NOVEL_GENRES, subsOf } from '@/lib/novelGenres';
import {
  CONFIRM_ACTIONS_ROW_CLASS, CONFIRM_REQUIRED_CODE, CONFIRM_REQUIRED_HINT, FORCE_REASON_MAX, MACHINE_PASSED_CONFIRM_DESC,
  MACHINE_PASSED_CONFIRM_TITLE, NO_QUERIES_TEXT, PASSED_TOOLTIP, PROJECT_CREATE_FAILED_TEXT,
  RECHECK_BUTTON_TEXT, RECHECK_FAILED_TEXT, RECHECK_RUNNING_TEXT, RECHECK_TIMEOUT_TEXT, RECHECK_UNKNOWN_HINT,
  REVIEW_CONFIRM_DESC, REVIEW_CONFIRM_TITLE, REVIEW_REASON_PLACEHOLDER, SCORE_GAP_TIP, SCORE_MODEL_NOTE,
  canRecheck, confirmActionClass, confirmKindOf, confirmSubmitText, confirmTargetHint, createActionClass, createGate, describeCreation, duplicateLabel, forceReasonCheck,
  CANDIDATES_HEADING, CHECK_DIAGNOSIS_HEADING, NO_ELEMENT_EVIDENCE_HINT, NO_ELEMENT_EVIDENCE_TEXT,
  OUR_ELEMENTS_HEADING, collisionSummaryText, formatElements, formatQueryItems,
  forceReasonErrorText, gateSyncNotice, needsHumanConfirm, originalityChipClass,
  parseCheckDiagnosis, summarizeHits,
  originalityCoverage, originalityMeta, parseCreateFailure, parseOriginalityDetail, parseOriginalityError,
  reasonHintState, recheckErrorText, recheckRetrySeconds, recheckRetryText, shouldSyncAfterGate,
  originalityChipStyle, stashCreationResult,
} from '@/lib/drama';
import CreateNovelDialog from '@/components/CreateNovelDialog';
import InspirationRichText, { type PlaceholderRenderContext } from '@/components/InspirationRichText';
import NameSlotPopover, { type SlotAnchor } from '@/components/NameSlotPopover';

/* ============================================================
   灵感 · 详情页（选题卡 / 双 payload / 评分 / 来源 / 生成信息）
   布局：桌面左 2/3 内容 + 右 1/3 评分·生成信息·操作；移动端单栏、操作吸底
   规范：docs/inspiration-ps.md §5.2 / §9
   ============================================================ */

function goto(hash: string) {
  if (typeof window !== 'undefined') window.location.hash = hash;
}
function errMsg(e: unknown): string {
  return String((errToLog(e) as any)?.message || e || '未知错误').replace(/^HTTP \d+:\s*/, '');
}
function notifyInspirationRefreshed() {
  window.dispatchEvent(new CustomEvent('app:inspiration-refreshed'));
}

/** 后端 *_json 字段可能是对象或 JSON 字符串，统一安全取对象 */
function asJson(v: any): Record<string, any> {
  if (v == null) return {};
  if (typeof v === 'object') return Array.isArray(v) ? {} : (v as Record<string, any>);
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

// ---------------- Toast ----------------
type Toast = { id: number; type: 'success' | 'error' | 'info'; title: string; desc?: string };
function useToasts() {
  const [items, setItems] = useState<Toast[]>([]);
  const push = useCallback((type: Toast['type'], title: string, desc?: string) => {
    const id = Date.now() + Math.random();
    setItems(x => [...x, { id, type, title, desc }]);
    setTimeout(() => setItems(x => x.filter(i => i.id !== id)), 4200);
  }, []);
  const tone = (t: Toast['type']) =>
    t === 'success' ? { b: 'var(--status-success-bg)', c: 'var(--status-success-fg)' }
      : t === 'error' ? { b: 'var(--status-error-bg)', c: 'var(--status-error-fg)' }
        : { b: 'var(--brand-500)', c: 'var(--brand-300)' };
  const view = (
    <div className="fixed right-5 bottom-5 z-[70] flex flex-col gap-2 w-[330px]">
      {items.map(t => (
        <div key={t.id} className="animate-slide-in-right rounded-lg px-3.5 py-2.5 text-[12.5px] flex items-start gap-2.5"
          style={{ background: 'rgb(var(--ink-100))', border: `1px solid rgba(${tone(t.type).b},0.5)`, boxShadow: '0 16px 40px -18px rgba(0,0,0,0.8)' }}>
          <span className="mt-1 shrink-0 w-2 h-2 rounded-full" style={{ background: `rgb(${tone(t.type).c})` }} />
          <div className="min-w-0">
            <div style={{ color: `rgb(${tone(t.type).c})` }} className="font-medium leading-snug">{t.title}</div>
            {t.desc && <div className="text-ink-500 mt-0.5 leading-snug break-words">{t.desc}</div>}
          </div>
        </div>
      ))}
    </div>
  );
  return { push, view };
}

// ---------------- 通用小组件 ----------------
function StatusChip({ status }: { status: string }) {
  const meta = INSPIRATION_STATUS[(status as keyof typeof INSPIRATION_STATUS)] ?? { label: status || '—', tone: 'muted' as const };
  const s = toneChipStyle(meta.tone);
  return (
    <span className="chip" style={{ background: s.background, color: s.color }}>
      <span className="badge-dot" style={{ backgroundColor: s.color }} />
      {meta.label}
    </span>
  );
}

function Bar({ percent }: { percent: number }) {
  return (
    <div className="progress-track">
      <div className="progress-fill" style={{ width: `${Math.max(0, Math.min(100, percent))}%` }} />
    </div>
  );
}

function HelpTip({ title, children }: { title?: string; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  return (
    <span className="relative inline-flex items-center align-middle" onMouseEnter={() => setOpen(true)} onMouseLeave={() => setOpen(false)}>
      <button type="button" aria-label={title || '查看说明'} onClick={() => setOpen(v => !v)}
        className="inline-flex items-center justify-center rounded-full border transition-colors hover:opacity-80"
        style={{ width: 18, height: 18, fontSize: 11, fontWeight: 700, lineHeight: 1,
                 borderColor: 'rgb(var(--ink-400))', color: 'rgb(var(--ink-600))', background: 'rgb(var(--ink-200))' }}>?</button>
      {open && (
        <div className="absolute z-[60] left-0 top-6 p-3 animate-scale-in"
          style={{ width: 300, maxWidth: '80vw', background: 'rgb(var(--ink-100))',
                   border: '1px solid rgb(var(--ink-300))', borderRadius: 'var(--radius-md)',
                   boxShadow: '0 20px 50px -20px rgba(0,0,0,0.9)' }}>
          {title && <div className="text-[12px] font-semibold text-white mb-1.5">{title}</div>}
          <div className="text-[11.5px] text-ink-600 leading-relaxed">{children}</div>
        </div>
      )}
    </span>
  );
}

function SectionPanel({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div className="glass-panel p-5 sm:p-6 animate-fade-in">
      <div className="text-[12.5px] font-semibold text-white mb-3">{title}</div>
      {children}
    </div>
  );
}

function Row({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex gap-3 py-1.5">
      <div className="text-[11px] text-ink-500 w-[84px] shrink-0 pt-0.5">{label}</div>
      <div className="text-[13px] text-ink-700 min-w-0 flex-1 break-words whitespace-pre-wrap leading-6">{children}</div>
    </div>
  );
}

/**
 * W454：payload 附加字段只展示白名单内的公开键（中文标签）。
 * 白名单外（inference_notes / inference_missing / _qa / 未知键）一律不渲染到正文区；
 * `knownKeys` 已由上方固定行展示，避免重复。
 */
function ExtraRows({ obj, fields, knownKeys, ctx }: {
  obj: Record<string, any>;
  fields: readonly InspirationPayloadField[];
  knownKeys: string[];
  ctx: PlaceholderRenderContext;
}) {
  const extras = payloadExtraRows(obj, fields, knownKeys);
  if (!extras.length) return null;
  return (
    <>
      {extras.map(({ key, label, value }) => (
        <Row key={key} label={label}>
          <InspirationRichText text={typeof value === 'object' ? JSON.stringify(value, null, 2) : String(value)} ctx={ctx} />
        </Row>
      ))}
    </>
  );
}

/** 长线目标：阶段表（宽屏）与阶段卡（窄屏）共用同一份协议字段 */
function StoryArcStages({ stages, ctx }: {
  stages: NormalizedStoryArcStage[];
  ctx: PlaceholderRenderContext;
}) {
  return (
    <div className="py-1.5" data-story-arc-stages>
      <div className="text-[11px] text-ink-500 mb-2">阶段规划</div>

      {/* 1440 左栏约 685px：六列可读；更窄的桌面/平板用下方卡片，避免硬挤压与横向溢出 */}
      <div className="hidden min-[1400px]:block" data-story-arc-table-desktop>
        <div className="overflow-x-auto border border-ink-300" style={{ borderRadius: 'var(--radius-sm)' }} data-story-arc-table-wrap>
          <table className="w-full min-w-[620px] table-fixed text-[11.5px] leading-[1.6]" data-story-arc-table>
            <thead>
              <tr className="text-left text-[12px] text-ink-500" style={{ background: 'rgb(var(--ink-200))' }}>
                <th className="w-[11%] px-2 py-2 font-medium whitespace-nowrap">阶段</th>
                <th className="w-[11%] px-2 py-2 font-medium whitespace-nowrap">集数区间</th>
                <th className="w-[19.5%] px-2 py-2 font-medium">目标</th>
                <th className="w-[19.5%] px-2 py-2 font-medium">对手手段</th>
                <th className="w-[19.5%] px-2 py-2 font-medium">代价</th>
                <th className="w-[19.5%] px-2 py-2 font-medium">转折</th>
              </tr>
            </thead>
            <tbody>
              {stages.map((s, i) => (
                <tr key={i} className="border-t border-ink-300/70 align-top" data-story-stage-row={i + 1}>
                  <td className="px-2 py-2.5 text-ink-700 whitespace-nowrap">第 {i + 1} 阶段</td>
                  <td className="px-2 py-2.5 text-ink-600 tabular-nums whitespace-nowrap">{storyArcRangeLabel(s.range)}</td>
                  <td className="px-2 py-2.5 text-ink-700 break-words whitespace-pre-wrap">
                    {s.goal ? <InspirationRichText text={s.goal} ctx={ctx} /> : '—'}
                  </td>
                  <td className="px-2 py-2.5 text-ink-700 break-words whitespace-pre-wrap">
                    {s.opponent_move ? <InspirationRichText text={s.opponent_move} ctx={ctx} /> : '—'}
                  </td>
                  <td className="px-2 py-2.5 text-ink-700 break-words whitespace-pre-wrap">
                    {s.cost ? <InspirationRichText text={s.cost} ctx={ctx} /> : '—'}
                  </td>
                  <td className="px-2 py-2.5 text-ink-700 break-words whitespace-pre-wrap">
                    {s.turn ? <InspirationRichText text={s.turn} ctx={ctx} /> : '—'}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>

      <div className="min-[1400px]:hidden space-y-2.5" data-story-arc-cards>
        {stages.map((s, i) => (
          <div key={i} className="surface !p-3" data-story-stage-card={i + 1}>
            <div className="flex items-center justify-between gap-2 flex-wrap mb-1.5">
              <span className="text-[12px] font-medium text-ink-800">第 {i + 1} 阶段</span>
              <span className="text-[11px] text-ink-500 tabular-nums">{storyArcRangeLabel(s.range)}</span>
            </div>
            <div className="space-y-1">
              {([
                ['目标', s.goal],
                ['对手手段', s.opponent_move],
                ['代价', s.cost],
                ['转折', s.turn],
              ] as [string, string][]).map(([label, text]) => (
                <div key={label} className="flex gap-2 py-0.5">
                  <div className="text-[11px] text-ink-500 w-[56px] shrink-0 pt-0.5">{label}</div>
                  <div className="text-[12px] text-ink-700 min-w-0 flex-1 break-words whitespace-pre-wrap leading-5">
                    {text ? <InspirationRichText text={text} ctx={ctx} /> : '—'}
                  </div>
                </div>
              ))}
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}

/** W454：长线目标（旧条目 story_arc 为空时整块不显示） */
function StoryArcPanel({ arc, ctx }: {
  arc: NormalizedStoryArc;
  ctx: PlaceholderRenderContext;
}) {
  if (!storyArcHasContent(arc)) return null;
  return (
    <div data-story-arc>
      <SectionPanel title="长线目标">
        <Row label="终局目标">
          {arc.endgame_goal ? <InspirationRichText text={arc.endgame_goal} ctx={ctx} /> : '—'}
        </Row>
        <Row label="失败代价">
          {arc.stakes ? <InspirationRichText text={arc.stakes} ctx={ctx} /> : '—'}
        </Row>
        {arc.stages.length > 0 ? (
          <StoryArcStages stages={arc.stages} ctx={ctx} />
        ) : (
          <Row label="阶段规划">—</Row>
        )}
        <Row label="升级链">
          {arc.escalation ? <InspirationRichText text={arc.escalation} ctx={ctx} /> : '—'}
        </Row>
        <Row label="篇幅依据">
          {arc.why_this_length ? <InspirationRichText text={arc.why_this_length} ctx={ctx} /> : '—'}
        </Row>
      </SectionPanel>
    </div>
  );
}

/**
 * W454：生成信息里的「推断依据（内部）」折叠区。
 * 默认收起；收起时不挂载内容（内部备注不出现在默认 DOM，展开才渲染）。
 * 标签与正文中的英文键名转中文，不把 inference_notes 裸键展示给用户。
 */
function InferenceNotesDetails({ notes, ctx }: {
  notes: string;
  ctx: PlaceholderRenderContext;
}) {
  const [open, setOpen] = useState(false);
  const rows = useMemo(() => parseInferenceNotes(notes), [notes]);
  return (
    <details
      className="mt-4 border-t border-ink-300 pt-3"
      data-inference-notes
      onToggle={e => setOpen(e.currentTarget.open)}
    >
      <summary className="cursor-pointer select-none text-[11.5px] text-ink-500">推断依据（内部）</summary>
      {open && (
        <div className="mt-2.5 space-y-2.5" data-inference-notes-body>
          <div className="text-[10.5px] text-ink-500">仅内部排查可见，不进入正文。</div>
          {rows.length > 0 ? rows.map((row, i) => (
            <div key={i} data-inference-note-row>
              <div className="text-[10.5px] text-ink-500 mb-0.5">{row.label}</div>
              <div className="text-[11.5px] text-ink-700 leading-relaxed break-words whitespace-pre-wrap">
                <InspirationRichText text={row.text} ctx={ctx} />
              </div>
            </div>
          )) : (
            <div className="text-[11.5px] text-ink-500">暂无推断依据。</div>
          )}
        </div>
      )}
    </details>
  );
}

const PROTAGONIST_FIELDS: [string, string][] = [
  ['identity', '身份'], ['desire', '欲望'], ['obstacle', '阻碍'], ['golden_finger', '金手指'],
];

/* -------- 一键创建：两个独立按钮（小说 / 漫剧），状态互不影响 --------
   未创建：两个按钮同一样式（W284：平级的两条路，不用主/次层级区分）；
   已创建：对应按钮变为「已创建小说/漫剧」，点击跳转原项目，不再重复创建；
   后端限制一条灵感只能建一个项目，另一种点击会 409 → 调用方给可读提示。 */
function CreateActions({ createdType, createdRedirect, createBusy, compact, onCreate, blocked = false, blockTip, infoTip }: {
  createdType: string | null;
  createdRedirect: string;
  createBusy: 'novel' | 'drama' | null;
  /** 吸底栏用紧凑尺寸 */
  compact?: boolean;
  onCreate: (target: 'novel' | 'drama') => void;
  /** 原创风险 blocked / unknown / review：禁用并说明原因 */
  blocked?: boolean;
  blockTip?: string;
  /** 可点但需要说明（如 unchecked：创建时会自动检查） */
  infoTip?: string;
}) {
  const novelCreated = createdType === 'novel';
  const dramaCreated = createdType === 'drama';
  const novelLabel = novelCreated ? '已创建小说' : (createBusy === 'novel' ? '创建中…' : '一键创建小说');
  const dramaLabel = dramaCreated ? '已创建漫剧' : (createBusy === 'drama' ? '创建中…' : '一键创建漫剧');
  const titleFor = (created: boolean, target: string) =>
    created ? '点击查看已创建的项目'
      : (blocked ? (blockTip || '项目已因原创风险阻止创建')
        : (infoTip || `创建${target === 'novel' ? '小说' : '漫剧草稿'}项目`));

  // 类名只由「是否已创建 / 是否紧凑」决定，与目标无关 → 两个按钮同状态下必然同一样式
  const novelBtn = (
    <button type="button"
      className={createActionClass(novelCreated, !!compact)}
      disabled={createBusy === 'novel' || (blocked && !novelCreated)}
      title={titleFor(novelCreated, 'novel')}
      onClick={() => (novelCreated && createdRedirect) ? goto(createdRedirect) : onCreate('novel')}>
      {novelLabel}
    </button>
  );
  const dramaBtn = (
    <button type="button"
      className={createActionClass(dramaCreated, !!compact)}
      disabled={createBusy === 'drama' || (blocked && !dramaCreated)}
      title={titleFor(dramaCreated, 'drama')}
      onClick={() => (dramaCreated && createdRedirect) ? goto(createdRedirect) : onCreate('drama')}>
      {dramaLabel}
    </button>
  );

  if (compact) {
    return (
      <div className="flex items-center gap-2 flex-1 min-w-0">
        {novelBtn}
        {dramaBtn}
      </div>
    );
  }
  return (
    <div className="space-y-2.5">
      {novelBtn}
      {dramaBtn}
    </div>
  );
}

/* ============================ 详情页主体 ============================ */
export default function InspirationDetailPage({ id }: { id: string }) {
  const { push, view } = useToasts();
  const [d, setD] = useState<Record<string, any> | null>(null);
  const [runInfo, setRunInfo] = useState<Record<string, any> | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [editing, setEditing] = useState(false);
  const [createBusy, setCreateBusy] = useState<'novel' | 'drama' | null>(null);
  // 原创风险：详情抽屉 + 创建被拒时的就地红条
  const [riskOpen, setRiskOpen] = useState(false);
  // 就地红条：originality = 原创闸门拒绝；create = 建项目失败（已回滚，与原创风险无关，标题与文案不许混）
  const [gateError, setGateError] = useState<{ kind: 'originality' | 'create'; code: string; reason: string; note?: string } | null>(null);
  // review 人工确认（原位确认区，不弹窗；理由不持久化）
  const [forceTarget, setForceTarget] = useState<'novel' | 'drama' | null>(null);
  const [forceReason, setForceReason] = useState('');
  // R5：用户「碰过」理由（点过一次提交 / 失焦且为空）之后，空理由才由灰色提示转红
  const [reasonTouched, setReasonTouched] = useState(false);
  // W290：unknown / unchecked 的「重新检查」（检查要 50–90 秒，必须让用户看到在跑）
  const [rechecking, setRechecking] = useState(false);
  const [recheckMsg, setRecheckMsg] = useState<{ kind: 'error' | 'warn' | 'ok'; text: string } | null>(null);
  const [retryLeft, setRetryLeft] = useState(0);   // 429 倒计时：归零前按钮保持禁用
  // R14：收到 409 ITEM_ORIGINALITY_CONFIRM_REQUIRED 时就地展开确认区（本地 needs_human_confirm 可能是旧数据 / 缓存）
  const [confirmRequired, setConfirmRequired] = useState(false);
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);
  // 一键创建 422 + missing_fields → 「补全后创建」弹窗（复用 CreateNovelDialog）
  const [prefill, setPrefill] = useState<null | { missingFields: string[]; message: string }>(null);
  const [confirm, setConfirm] = useState<null | { title: string; desc: string; danger?: boolean; confirmText: string; onConfirm: () => void }>(null);

  // W400：占位符槽位 / 名称台账 / 选名弹层
  const [ledgerMap, setLedgerMap] = useState<LedgerMap>({});
  const [ledgerLoading, setLedgerLoading] = useState(false);
  const [ledgerError, setLedgerError] = useState('');
  const [ledgerReload, setLedgerReload] = useState(0);
  const [slotPopover, setSlotPopover] = useState<null | { spec: NameSlotSpec; anchor: SlotAnchor | null; narrow: boolean }>(null);
  // 旧条目 name_slots=null → 不渲染 chip / 不读台账 / 不显示警告；新条目可能是 []（无专名）或槽位数组
  const nameSlots = useMemo(() => normalizeNameSlots(d?.name_slots), [d?.name_slots]);
  const slotsEnabled = nameSlots !== null;

  useEffect(() => {
    if (!d?.id || !slotsEnabled) {
      setLedgerMap({});
      setLedgerError('');
      setLedgerLoading(false);
      return;
    }
    let alive = true;
    setLedgerLoading(true);
    setLedgerError('');
    api.namingLedger('inspiration', id)
      .then(resp => {
        if (!alive) return;
        setLedgerMap(mergeLedgerEntries(resp?.items));
      })
      .catch(e => {
        if (!alive) return;
        // 台账失败：全部按未解析显示（不崩），给可读错误 + 重试
        setLedgerMap({});
        setLedgerError(errMsg(e) || '台账读取失败');
      })
      .finally(() => { if (alive) setLedgerLoading(false); });
    return () => { alive = false; };
  }, [id, d?.id, slotsEnabled, ledgerReload]);

  useEffect(() => { setSlotPopover(null); }, [id]);

  const load = useCallback(async () => {
    setLoading(true); setError('');
    try {
      const item = await api.inspirationGet(id);
      setD(item);
      // 触发方式/模型名等生成信息部分挂在 run 上，尽力补全（失败不影响主内容）
      const rid = item?.run_id;
      if (rid) {
        api.inspirationRunGet(String(rid)).then(setRunInfo).catch(() => { setRunInfo(null); });
      }
    } catch (e) {
      setError(errMsg(e));
    } finally { setLoading(false); }
  }, [id]);

  useEffect(() => { load(); }, [load]);

  /* -------- R5：409 之后按后端落库的真实状态同步界面 --------
     后端闸门跑完会把 originality_status 写库并 commit（`_persist_check`），409 错误体里也带着这个状态。
     不刷新的话界面会「红条说不行、按钮还亮着」。
     - 先用错误体里的状态立刻收口（不等详情回来）；blocked / unknown 按契约不会要人工确认，先收起确认区；
     - 再重新拉一次详情，用返回的真实状态刷新徽标、门禁与风险证据；
     - 仍需人工确认（`needs_human_confirm`）→ 确认区保持/展开，可补更完整的理由重试；
     - 否则 → 收起确认区、清掉理由，不留任何放行入口；
     - 拉取失败 → 不静默，红条里明说「状态可能已变化，请刷新页面」。 */
  const syncAfterGate = useCallback(async (target: 'novel' | 'drama', bodyStatus: string) => {
    const closeArea = () => {
      setForceTarget(null); setForceReason(''); setReasonTouched(false); setConfirmRequired(false);
    };
    if (bodyStatus) {
      setD(prev => (prev ? { ...prev, originality_status: bodyStatus } : prev));
      // 契约（W295）：blocked / unknown 的 needs_human_confirm 恒为 false
      if (bodyStatus === 'blocked' || bodyStatus === 'unknown') closeArea();
    }
    try {
      const item = await api.inspirationGet(id);
      setD(item);
      const need = needsHumanConfirm(item as any);
      if (need) setForceTarget(prev => prev ?? target);
      else closeArea();
      notifyInspirationRefreshed();
      return { ok: true, needsConfirm: need };
    } catch {
      return { ok: false, needsConfirm: false };
    }
  }, [id]);

  /* -------- W290：重新检查（只对 unknown / unchecked） -------- */
  // 429 倒计时：每秒减一，归零后按钮恢复可点
  useEffect(() => {
    if (retryLeft <= 0) return;
    const t = setTimeout(() => setRetryLeft(s => Math.max(0, s - 1)), 1000);
    return () => clearTimeout(t);
  }, [retryLeft]);

  // W291：路由离开 / 卸载时取消在途重查，并且之后不再 setState
  const recheckAbortRef = useRef<AbortController | null>(null);
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; recheckAbortRef.current?.abort(); };
  }, [id]);

  const doRecheck = useCallback(async () => {
    if (rechecking || retryLeft > 0) return;
    setRechecking(true); setRecheckMsg(null);
    const ctl = new AbortController();
    recheckAbortRef.current = ctl;
    try {
      // 150 秒超时由 api 层兜底；这里只管取消
      const r = await api.inspirationRecheck(id, { signal: ctl.signal });
      const st = String((r as any)?.originality_status || '');
      if (!mountedRef.current) return;
      // 就地刷新：先用响应里的状态换徽标与门禁，再静默重拉详情换抽屉内容（不整页刷新）
      if (st) setD(prev => (prev ? { ...prev, originality_status: st } : prev));
      try {
        const item = await api.inspirationGet(id);
        if (mountedRef.current) setD(item);
      } catch { /* 详情拉不到就保留响应里的状态 */ }
      if (!mountedRef.current) return;
      notifyInspirationRefreshed();
      setRecheckMsg({ kind: 'ok', text: `检查完成，结论：${originalityMeta(st).label}` });
    } catch (e) {
      // 取消（卸载 / 路由离开）：静默，不提示、不 setState
      if ((e as any)?.aborted || !mountedRef.current) return;
      if (Number((e as any)?.status) === 429) {
        // 读 Retry-After 的秒数：按钮在这段时间内保持禁用并倒计时
        const sec = recheckRetrySeconds(e as any) ?? 60;
        setRetryLeft(sec);
        setRecheckMsg({ kind: 'warn', text: recheckRetryText(sec) });
      } else if ((e as any)?.timeout) {
        // W291：超时不说「失败」（后端可能真的跑完并落库了），也不自动重试
        setRecheckMsg({ kind: 'warn', text: RECHECK_TIMEOUT_TEXT });
      } else {
        const t = recheckErrorText((e as any)?.body);
        setRecheckMsg({ kind: 'error', text: t.hit ? t.text : RECHECK_FAILED_TEXT });
      }
    } finally {
      if (recheckAbortRef.current === ctl) recheckAbortRef.current = null;
      if (mountedRef.current) setRechecking(false);
    }
  }, [id, rechecking, retryLeft]);

  /* -------- 一键创建（§5.4）：小说 / 漫剧两个独立入口 -------- */
  const doCreate = useCallback(async (target: 'novel' | 'drama', forceReason?: string) => {
    setMobileMenuOpen(false);
    if (createBusy) return;
    setGateError(null);
    setCreateBusy(target);
    try {
      const r = await api.inspirationCreate(id, forceReason
        ? { target_type: target, force: true, force_reason: forceReason }
        : { target_type: target });
      // 创建成功：确认区收起，理由清空（不留在界面上）
      setForceTarget(null); setForceReason(''); setReasonTouched(false); setConfirmRequired(false);
      // 漫剧：画幅/时长/说明一律以创建响应为准（后端锁定 9:16、默认 120 秒），
      // 不读灵感卡 drama_payload 的推断值；老后端缺字段时安全回退
      if (target === 'drama') {
        const c = describeCreation(r);
        const desc = [c.line, ...c.notes].filter(Boolean).join('；');
        push('success', '漫剧项目已创建', desc || (r.project_id ? `项目 ${r.project_id}` : undefined));
        if (r.project_id) stashCreationResult(r.project_id, c);
      } else {
        push('success', '小说项目已创建', r.project_id ? `项目 ${r.project_id}` : undefined);
      }
      notifyInspirationRefreshed();
      if (r.redirect) { goto(r.redirect); return; }
      load();
    } catch (e) {
      if (e instanceof InspirationCreateValidationError) {
        const fr = forceReasonErrorText((e as any).body);
        if (fr.hit) {
          // 后端 422 兜底：理由为空 / 超长（确认区保持打开，理由提示转红）
          setGateError({ kind: 'originality', code: fr.code, reason: fr.text });
          setReasonTouched(true);
          return;
        }
        if (target === 'novel') {
          // 灵感层校验失败 → 弹「补全后创建」，预填已有字段，确认后带 overrides 重调同一接口
          setPrefill({ missingFields: e.missingFields, message: e.message });
        } else {
          push('error', '创建漫剧草稿失败', e.message);
        }
      } else {
        // 原创闸门 409：就地红条显示 code 与原因（不只弹 toast）
        const parsed = parseOriginalityError((e as any)?.body);
        if (parsed.code === CONFIRM_REQUIRED_CODE) {
          // R14：本地 needs_human_confirm 是旧数据 / 缓存时，后端兜底拦下 → 就地展开确认区（不是只弹红条）
          setGateError({ kind: 'originality', code: parsed.code, reason: parsed.reason });
          setConfirmRequired(true);
          setForceTarget(target);
          push('error', '需要人工确认', parsed.reason || parsed.code);
          return;
        }
        if (parsed.blocked) {
          setGateError({ kind: 'originality', code: parsed.code, reason: parsed.reason, note: '' });
          push('error', '创建被原创闸门拒绝', parsed.reason || parsed.code);
          if (shouldSyncAfterGate(parsed.code)) {
            // R5：闸门已把真实状态落库 → 重新拉详情刷新徽标与门禁（每个 409 只同步一次）
            const synced = await syncAfterGate(target, parsed.status);
            setGateError(prev => (prev ? { ...prev, note: gateSyncNotice(synced.ok, synced.needsConfirm) } : prev));
          }
          return;
        }
        // W273：闸门已过、建项目中途失败（后端已回滚）→ 就地红条 + 固定中文文案；与原创风险无关，文案不许混
        const failure = parseCreateFailure((e as any)?.body);
        if (failure.hit) {
          setGateError({ kind: 'create', code: failure.code, reason: failure.text });
          push('error', '创建项目失败', failure.text);
          return;
        }
        // 409：一条灵感只能创建一个项目（或已淘汰/已替代）→ 可读提示。按 status 判断，不靠文案里的「HTTP 409」
        if (Number((e as any)?.status) === 409) {
          const detail = errMsg(e) || '该灵感已创建过项目';
          push('error', '无法重复创建项目', `${detail}。一条灵感只能创建一个项目；可点击「已创建${target === 'novel' ? '小说' : '漫剧'}」按钮旁的另一状态查看已有项目。`);
          return;
        }
        // 其它带 code 的失败：显示真实 code + 原文原因（不吞 code、不臆造文案）
        if (failure.code) {
          setGateError({ kind: 'create', code: failure.code, reason: failure.reason || '未提供原因' });
          push('error', '创建项目失败', `${failure.code}${failure.reason ? `：${failure.reason}` : ''}`);
          return;
        }
        push('error', target === 'novel' ? '创建小说项目失败' : '创建漫剧草稿失败', errMsg(e));
      }
    } finally { setCreateBusy(null); }
  }, [id, createBusy, push, load, syncAfterGate]);

  /* -------- 淘汰（§5.2 状态流转） -------- */
  const doReject = useCallback(async () => {
    try {
      await api.inspirationReject(id);
      push('success', '已淘汰该灵感');
      notifyInspirationRefreshed();
      load();
    } catch (e) {
      push('error', '淘汰失败', errMsg(e));
    }
  }, [id, push, load]);

  /* -------- 重新生成：旧条目 → superseded，跳回列表看进度 -------- */
  const doRegenerate = useCallback(async () => {
    try {
      await api.inspirationRegenerate(id);
      push('info', '已开始重新生成', '当前条目将被标记为「已替代」');
      notifyInspirationRefreshed();
      goto('#/inspiration');
    } catch (e) {
      push('error', '重新生成失败', errMsg(e));
    }
  }, [id, push]);

  /* -------- R15：确认区抢焦点（hooks 必须都在早退之前，否则渲染钩子数量不一致 → React #310） -------- */
  const desktopAreaRef = useRef<HTMLDivElement>(null);
  const desktopReasonRef = useRef<HTMLTextAreaElement>(null);
  const stickyReasonRef = useRef<HTMLTextAreaElement>(null);
  const prevForceTargetRef = useRef<'novel' | 'drama' | null>(null);
  // 只在「收起 → 展开」时抢焦点（切换目标时不抢，免得把用户从按钮上拽走）。
  // 不用 autoFocus：移动端页面内与吸底各有一份，autoFocus 会先聚焦页面内那份，把页面滚到几千像素外。
  useEffect(() => {
    const prev = prevForceTargetRef.current;
    prevForceTargetRef.current = forceTarget;
    if (!forceTarget || prev) return;
    // 与吸底栏的 lg:hidden 同一个断点
    if (window.matchMedia('(min-width: 1024px)').matches) {
      desktopReasonRef.current?.focus();
      // 矮视口下确认区可能超出首屏：只保证「两个按钮」可见（按钮行已在视口内就不滚，底部内边距被裁掉几像素不算）
      desktopAreaRef.current?.lastElementChild?.scrollIntoView({ block: 'nearest' });
    } else {
      stickyReasonRef.current?.focus({ preventScroll: true });
    }
  }, [forceTarget]);

  if (loading) {
    return (
      <div className="space-y-5 max-w-3xl">
        {view}
        <div className="skeleton h-9 w-40" />
        <div className="skeleton h-7 w-2/3" />
        <div className="glass-panel p-6 space-y-3">{[1, 2, 3, 4].map(i => <div key={i} className="skeleton h-5 w-full" />)}</div>
        <div className="glass-panel p-6 space-y-3">{[1, 2, 3].map(i => <div key={i} className="skeleton h-5 w-full" />)}</div>
      </div>
    );
  }

  if (error || !d) {
    return (
      <div className="space-y-5">
        {view}
        <div className="glass-panel p-10 text-center">
          <div className="text-[14px] text-ink-700 font-medium">灵感详情加载失败</div>
          <div className="text-[12px] text-ink-500 mt-1 break-words">{error || '灵感不存在或已被删除'}</div>
          <div className="mt-4 flex items-center justify-center gap-2">
            <button className="btn-ghost" onClick={load}>重试</button>
            <button className="btn-ghost" onClick={() => goto('#/inspiration')}>返回灵感库</button>
          </div>
        </div>
      </div>
    );
  }

  /* -------- 解析展示数据 -------- */
  const novelPayload = asJson(d.novel_payload_json ?? d.novel_payload);
  const dramaPayload = asJson(d.drama_payload_json ?? d.drama_payload);
  const storyArc = normalizeStoryArc((d as InspirationStoryArcField).story_arc);
  const inferenceNotes = collectInferenceNotes([dramaPayload, novelPayload]);
  const protagonist = asJson(d.protagonist_json);
  const scale = asJson(d.scale_json);
  const sources = (Array.isArray(d.sources) ? d.sources : []).slice()
    .sort((a: any, b: any) => (Number(a.sort_order ?? 0) - Number(b.sort_order ?? 0)) || (Number(a.id ?? 0) - Number(b.id ?? 0)));

  const scoreTotal = Number(d.score_total ?? 0);
  const createdType: string | null = d.created_project_type ?? null;
  const createdId: string = d.created_project_id ?? '';
  const canReject = d.status === 'new';
  const canRegenerate = d.status === 'new' || d.status === 'adopted';

  const createdRedirect = createdType === 'novel' ? `#/novel/${createdId}` : createdType === 'drama' ? `#/drama/${createdId}` : '';

  const scaleLines: string[] = [];
  if (scale.chapters || scale.words_per_chapter) scaleLines.push(`小说：${scale.chapters ?? '—'} 章 × 每章 ${scale.words_per_chapter ?? '—'} 字`);
  if (scale.episodes || scale.duration_sec) scaleLines.push(`漫剧：${scale.episodes ?? '—'} 集 × 单集 ${scale.duration_sec ?? '—'} 秒`);

  // W400：占位符渲染上下文 / 未命名提示 / 复制 / 创建预填（旧条目 name_slots=null 原样不解析）
  const nameWarnings: string[] = slotsEnabled && Array.isArray(d.name_warnings)
    ? d.name_warnings.filter((x: any) => typeof x === 'string' && x.trim())
    : [];
  const unresolvedSlots = slotsEnabled ? unresolvedSlotsInItem(d, ledgerMap) : [];
  const copyHint = unresolvedSlots.length ? `还有 ${unresolvedSlots.length} 个未命名` : '';
  const richCtx: PlaceholderRenderContext = {
    enabled: slotsEnabled,
    slots: nameSlots,
    ledgerMap,
    onOpenSlot: (spec, anchor, narrow) => setSlotPopover({ spec, anchor, narrow }),
  };
  const copyAs = async (mode: 'resolved' | 'raw') => {
    const text = buildInspirationCopyText(d, mode, ledgerMap);
    if (!text.trim()) {
      push('info', '没有可复制的文本');
      return;
    }
    const ok = await copyToClipboard(text);
    if (!ok) {
      push('error', '复制失败', '浏览器未允许访问剪贴板，请手动选中复制');
      return;
    }
    const n = unresolvedSlots.length;
    if (mode === 'raw') {
      push('success', '已复制为占位符', n ? `含 ${n} 个未命名占位符` : undefined);
    } else if (n > 0) {
      push('info', '已复制为成稿', `还有 ${n} 个未命名，占位符已原样保留`);
    } else {
      push('success', '已复制为成稿');
    }
  };
  const prefillTheme = prefillSafeText(novelPayload.theme || d.theme || '', nameSlots, ledgerMap);
  const prefillNotes = prefillSafeText(novelPayload.notes || '', nameSlots, ledgerMap);

  // 原创风险：徽标 / 抽屉数据 / 是否禁止建项目
  const originalityStatus = String((d as any)?.originality_status || 'unchecked');
  const oMeta = originalityMeta(originalityStatus);
  // 原创徽标必须用 drama 的 originalityChipStyle（它才有 bad → 红，以及「未检查」的描边）；
  // 本文件其它 chip 仍用 inspiration 的那个。混用会让 blocked 徽标渲染成灰色（真实数据截图查出来的缺陷，见 R7）。
  const oStyle = originalityChipStyle(originalityStatus);
  // W290：只有 unknown / unchecked 给「重新检查」入口；blocked / review 走人工确认那条路
  const showRecheck = canRecheck(originalityStatus);
  // R13：passed = 机器没找到重合 ≠ 原创，给 tooltip
  const isPassed = originalityStatus === 'passed';
  // R14：确认区显示条件 = 后端 needs_human_confirm === true（或 409 CONFIRM_REQUIRED 的兜底标记）；文案按来源分两套
  const needConfirm = needsHumanConfirm(d as any) || confirmRequired;
  const confirmKind = confirmKindOf(originalityStatus);
  const confirmTitle = confirmKind === 'review' ? REVIEW_CONFIRM_TITLE : MACHINE_PASSED_CONFIRM_TITLE;
  const confirmDesc = confirmKind === 'review' ? REVIEW_CONFIRM_DESC : MACHINE_PASSED_CONFIRM_DESC;
  const oDetail = parseOriginalityDetail((d as any)?.originality);
  // 检索式按「格式化后还剩几行」判断：有原始数据但全是空条目时也算没有，不能渲染一个空区块
  const queryLines = formatQueryItems(oDetail.queries);
  const gate = createGate(originalityStatus);
  const createBlocked = gate.disabled;
  const dupLabel = duplicateLabel(d as any);

  /* 一键创建：桌面右栏（纵向全宽）与移动吸底（紧凑横排）共用同一状态 */
  const reasonCheck = forceReasonCheck(forceReason);
  const usedPct = (forceReason.trim().length / FORCE_REASON_MAX) * 100;
  // R5：初始只有灰色提示；点过一次提交 / 失焦且为空之后才转红；理由合格则不显示
  const reasonHint = reasonHintState(reasonCheck.ok, reasonTouched);

  // 就地红条：渲染在操作面板里（不藏在页面顶部）。R15 起放在面板末尾、确认区之前——
  // 放在顶部会把两个创建按钮整体往下推（红条实测高 93px，还要加 10px 间距），与「展开时按钮不动」的口径不一致。
  const gateErrorBar = gateError ? (
    <div className="rounded-lg px-3 py-2.5 flex items-start gap-2"
      style={{ background: 'rgba(var(--status-error-bg),0.10)', border: '1px solid rgba(var(--status-error-bg),0.4)' }}
      role="alert">
      <span className="badge-dot shrink-0 mt-1" style={{ background: 'rgb(var(--status-error-fg))' }} />
      <div className="min-w-0 text-[12px]" style={{ color: 'rgb(var(--status-error-fg))' }}>
        <div>{gateError.kind === 'create' ? '创建项目失败' : '创建被原创闸门拒绝'}{gateError.code ? `（${gateError.code}）` : ''}</div>
        <div className="text-[11px] mt-0.5 break-words">{gateError.reason || '未提供原因'}</div>
        {/* R5：同步结果——刷新失败要明说；仍是 review 则给下一步 */}
        {gateError.note && (
          <div className="text-[11px] mt-1 pt-1 break-words"
            style={{ borderTop: '1px solid rgba(var(--status-error-bg),0.25)' }}>{gateError.note}</div>
        )}
      </div>
    </div>
  ) : null;

  // R14：确认区渲染在操作按钮下方（展开即见，不弹窗）。显示条件只认后端的 needs_human_confirm，
  // 加上「409 CONFIRM_REQUIRED 兜底展开」的本地标记；文案按来源分两套。
  // R15：页面内面板与移动端吸底各渲染一份、共用同一份状态；refs 只用来给「当前可见的那一份」抢焦点。
  const confirmOpen = needConfirm && !!forceTarget;
  const renderConfirmArea = (
    areaRef: RefObject<HTMLDivElement> | null,
    reasonRef: RefObject<HTMLTextAreaElement>,
  ) => {
    if (!confirmOpen || !forceTarget) return null;
    return (
    <div ref={areaRef} className="rounded-lg p-3 space-y-2"
      style={{ background: 'rgba(var(--status-warn-bg),0.08)', border: '1px solid rgba(var(--status-warn-bg),0.35)' }}>
      <div className="text-[12px] font-semibold text-white">{confirmTitle}</div>
      {/* R16：说清这次确认会建什么（点另一个创建按钮会切换） */}
      <div className="text-[11px] text-ink-500">{confirmTargetHint(forceTarget)}</div>
      <div className="text-[11px] text-ink-600 leading-5">{confirmDesc}</div>
      {confirmRequired && (
        <div className="text-[11px]" style={{ color: 'rgb(var(--status-warn-fg))' }}>{CONFIRM_REQUIRED_HINT}</div>
      )}
      <div className="space-y-1">
        <textarea ref={reasonRef} className="input text-[12px] w-full" rows={3}
          data-force-reason="1"
          maxLength={FORCE_REASON_MAX}
          placeholder={REVIEW_REASON_PLACEHOLDER}
          value={forceReason}
          onChange={e => setForceReason(e.target.value)}
          onBlur={e => {
            // 页面内与吸底两处确认区共用一份理由：焦点在两份之间移动不算「用户离开输入框」
            const next = e.relatedTarget as HTMLElement | null;
            if (next?.dataset?.forceReason === '1') return;
            if (!reasonCheck.ok) setReasonTouched(true);
          }} />
        {/* 只留一个口径：剩余字数；用掉 ≥90% 变警示色 */}
        <div className="text-[11px]"
          style={usedPct >= 90 ? { color: 'rgb(var(--status-warn-fg))' } : { color: 'rgb(var(--ink-500))' }}>
          剩余 {reasonCheck.remaining} 字
        </div>
        {/* 同一句文案：未触碰时灰色提示，触碰后（点过提交 / 失焦且为空）才转红 */}
        {reasonHint !== 'none' && (
          <div className="text-[11px]"
            style={reasonHint === 'error' ? { color: 'rgb(var(--status-error-fg))' } : { color: 'rgb(var(--ink-500))' }}
            role={reasonHint === 'error' ? 'alert' : undefined}>{reasonCheck.error}</div>
        )}
      </div>
      {/* R15：两列等宽栅格 + 两个按钮都 w-full（尺寸类逐个相同，只有颜色层不同） */}
      <div className={CONFIRM_ACTIONS_ROW_CLASS}>
        <span className="relative min-w-0">
          <button type="button" className={confirmActionClass('submit')}
            disabled={!reasonCheck.ok || !!createBusy}
            title={reasonCheck.ok ? undefined : reasonCheck.error}
            onClick={() => { if (forceTarget && reasonCheck.ok) void doCreate(forceTarget, reasonCheck.reason); }}>
            {confirmSubmitText(forceTarget, !!createBusy)}
          </button>
          {/* 禁用按钮的点击不会触发 onClick：盖一层透明捕获，把「点过一次提交」记为已触碰 → 提示转红。
              按钮本身仍是 disabled（不会提交），这里只负责把用户的尝试变成反馈。 */}
          {!reasonCheck.ok && (
            <span className="absolute inset-0 cursor-not-allowed" title={reasonCheck.error}
              onClick={() => setReasonTouched(true)} />
          )}
        </span>
        <button type="button" className={confirmActionClass('cancel')}
          disabled={!!createBusy}
          onClick={() => { setForceTarget(null); setForceReason(''); setReasonTouched(false); setConfirmRequired(false); }}>
          取消
        </button>
      </div>
    </div>
    );
  };

  const onCreateClick = (target: 'novel' | 'drama') => {
    if (needConfirm) {
      // 需要人工确认（review / 机器未发现重合）：先展开原位确认区，不直接创建
      setGateError(null);
      // 重新展开时回到初始态（灰色提示，不带上次留下的红字）
      if (forceTarget == null) setReasonTouched(false);
      setForceTarget(target);
      return;
    }
    void doCreate(target);
  };

  const createActions = (
    <CreateActions
      createdType={createdType}
      createdRedirect={createdRedirect}
      createBusy={createBusy}
      onCreate={onCreateClick}
      blocked={createBlocked}
      blockTip={gate.tip}
      infoTip={gate.disabled ? undefined : gate.tip}
    />
  );
  const createActionsCompact = (
    <CreateActions
      createdType={createdType}
      createdRedirect={createdRedirect}
      createBusy={createBusy}
      compact
      onCreate={onCreateClick}
      blocked={createBlocked}
      blockTip={gate.tip}
      infoTip={gate.disabled ? undefined : gate.tip}
    />
  );

  return (
    <div className="space-y-5 pb-16 lg:pb-0">
      {view}

      {/* 原创风险徽标（点击展开详情）+ 重新检查（仅 unknown / unchecked）+ 重复标记 */}
      <div className="flex items-center gap-2 flex-wrap">
        <span className="relative inline-flex group">
          <button type="button" className={originalityChipClass()} style={oStyle}
            aria-expanded={riskOpen} onClick={() => setRiskOpen(v => !v)}
            title={isPassed ? undefined : '查看原创风险详情'}
            aria-label={isPassed ? `${oMeta.label}：${PASSED_TOOLTIP}` : undefined}>
            <span className="badge-dot" style={{ backgroundColor: oStyle.color }} />
            {oMeta.label}
          </button>
          {/* R13：passed 只是「机器没找到重合」，悬停 / 聚焦时展开说明（不能当原创证明） */}
          {isPassed && (
            <span role="tooltip"
              className="pointer-events-none absolute left-0 top-full z-50 mt-1.5 hidden w-[260px] group-hover:block has-[:focus-visible]:block rounded-lg px-2.5 py-2 text-[11px] leading-4 whitespace-normal"
              style={{ background: 'rgb(var(--ink-100))', border: '1px solid rgb(var(--ink-300))', color: 'rgb(var(--ink-600))' }}>
              {PASSED_TOOLTIP}
            </span>
          )}
        </span>
        {showRecheck && (
          // 次按钮样式（不与两个创建按钮抢视觉）；不换行、不挤压徽标
          <button type="button" className="btn-ghost !py-1 !px-2 text-[11px] whitespace-nowrap shrink-0"
            disabled={rechecking || retryLeft > 0}
            title={rechecking ? '正在重新检查原创风险（可能要 50–90 秒）' : (retryLeft > 0 ? recheckRetryText(retryLeft) : '重新跑一次原创检查')}
            onClick={doRecheck}>
            {rechecking ? RECHECK_RUNNING_TEXT : (retryLeft > 0 ? recheckRetryText(retryLeft) : RECHECK_BUTTON_TEXT)}
          </button>
        )}
        {dupLabel && <span className="chip-soft chip !py-0.5">{dupLabel}</span>}
        <span className="text-[11px] text-ink-500">{riskOpen ? '收起详情' : '查看详情'}</span>
      </div>
      {/* 重新检查的就地提示：单独一行，不挤徽标 */}
      {recheckMsg && (
        <div className="text-[11px]"
          style={{ color: recheckMsg.kind === 'error' ? 'rgb(var(--status-error-fg))' : (recheckMsg.kind === 'warn' ? 'rgb(var(--status-warn-fg))' : 'rgb(var(--ink-500))') }}
          role={recheckMsg.kind === 'error' ? 'alert' : undefined}>{recheckMsg.text}</div>
      )}

      {/* W400：占位符软告警 / 台账读取失败（旧条目 name_slots=null 不显示） */}
      {slotsEnabled && nameWarnings.length > 0 && (
        <div className="text-[11px] text-ink-500 break-words" data-name-warning title={nameWarnings.join('\n')}>
          {nameWarnings.length} 处疑似未占位专名，建议人工检查
        </div>
      )}
      {slotsEnabled && ledgerLoading && (
        <div className="text-[11px] text-ink-500" data-ledger-loading>正在读取已选名字…</div>
      )}
      {slotsEnabled && ledgerError && (
        <div className="flex items-center gap-2 flex-wrap text-[11px]"
          style={{ color: 'rgb(var(--status-error-fg))' }} data-ledger-error role="alert">
          <span className="break-words">已选名字读取失败，暂按未命名显示：{ledgerError}</span>
          <button type="button" className="btn-ghost !py-0.5 !px-2 text-[11px]"
            onClick={() => setLedgerReload(n => n + 1)} data-ledger-retry>重试</button>
        </div>
      )}

      {riskOpen && (
        <div className="glass-panel p-4 space-y-2.5">
          <div className="text-[12.5px] font-semibold text-white">原创风险详情</div>
          <div className="flex items-center gap-3 flex-wrap text-[11px] text-ink-500">
            <span>判定：{originalityMeta(oDetail.status || originalityStatus).label}</span>
            {oDetail.riskLevel && <span>风险等级：{oDetail.riskLevel}</span>}
            {oDetail.score && <span>分数：{oDetail.score}</span>}
            <span>抓取时间：{oDetail.checkedAt ? formatDateTime(oDetail.checkedAt) : '—'}</span>
            <span>模型：{oDetail.model || '—'}</span>
            <span>模板版本：{oDetail.promptVersion || '—'}</span>
          </div>
          {/* R13：本次检查覆盖了什么、没覆盖什么 */}
          {oDetail.present && (
            <div className="text-[11px] text-ink-500">{originalityCoverage(oDetail)}</div>
          )}
          {/* W337：只有 unknown 才叫「失败原因」（红）；其它状态改叫「检查诊断」（中性），
              把后端的机器串翻成人话，但认不出的片段仍原样显示，不藏信息。 */}
          {oDetail.error && (() => {
            const diag = parseCheckDiagnosis(oDetail.error, oDetail.status || originalityStatus);
            return (
              <div className="space-y-1">
                <div className="text-[11.5px] break-words"
                  style={{ color: diag.tone === 'error' ? 'rgb(var(--status-error-fg))' : 'rgb(var(--ink-500))' }}>
                  {diag.heading}：{diag.text}
                </div>
                {originalityStatus === 'unknown' && (
                  <div className="text-[11.5px] text-ink-500">{RECHECK_UNKNOWN_HINT}</div>
                )}
              </div>
            );
          })()}
          {!oDetail.hasEvidence ? (
            <div className="text-[12px] text-ink-500">未执行外部检索</div>
          ) : (
            <>
              {oDetail.hits.length > 0 && (() => {
                // W337：这是「检索召回」，不是「命中」。每条候选给各自的判定与要素证据；
                // 同名信号（后端 W336 的 title_collision）是可选字段，没有就不渲染。
                const hitsView = summarizeHits(oDetail.hits);
                const collisionText = collisionSummaryText(hitsView);
                return (
                  <div className="space-y-1.5" data-originality-hits>
                    <div className="flex items-center gap-2 flex-wrap">
                      <span className="text-[11.5px] text-white">
                        {CANDIDATES_HEADING}（{hitsView.total} 条）
                      </span>
                      {hitsView.withEvidence > 0 && hitsView.withEvidence < hitsView.total && (
                        <span className="text-[10.5px] text-ink-500">
                          其中 {hitsView.withEvidence} 条有要素证据
                        </span>
                      )}
                    </div>
                    {collisionText && (
                      <div className="text-[11px] leading-5 break-words" style={{ color: 'rgb(var(--status-warn-fg))' }}
                        data-title-collision-summary>
                        {collisionText}
                      </div>
                    )}
                    {hitsView.views.map((h, i) => (
                      <div key={i} className="surface !p-2.5 space-y-1 text-[11.5px]"
                        style={{ borderRadius: 'var(--radius-sm)' }} data-hit-index={i}>
                        <div className="flex items-center gap-1.5 flex-wrap">
                          <span className="text-white">{h.title}</span>
                          {h.titleCollision && (
                            <span className="chip !py-0 !px-1.5 text-[10px] !h-[16px] !leading-[16px]"
                              style={{
                                background: 'rgba(var(--status-warn-bg),0.14)',
                                color: 'rgb(var(--status-warn-fg))',
                                border: '1px solid rgba(var(--status-warn-bg),0.42)',
                              }}
                              data-hit-collision>
                              同名作品
                            </span>
                          )}
                          <span className="text-[10.5px] text-ink-500" data-hit-risk>判定：{h.riskLabel}</span>
                        </div>
                        <div className="text-ink-500">
                          平台：{h.platform}
                          {h.url ? <> · <a className="underline underline-offset-2" href={h.url} target="_blank" rel="noreferrer">{h.url}</a></> : null}
                        </div>
                        {h.elementEvidence.length > 0 ? (
                          <ul className="space-y-0.5 text-ink-600" data-hit-evidence>
                            {h.elementEvidence.map((ev, j) => (
                              <li key={j} className="break-words">
                                <span className="text-ink-500">{ev.label}：</span>{ev.quote}
                              </li>
                            ))}
                          </ul>
                        ) : h.matchedElements.length > 0 ? (
                          <div className="text-ink-600 break-words" data-hit-evidence>
                            <span className="text-ink-500">要素：</span>{h.matchedElements.join('、')}
                            <span className="text-ink-500">（无引文）</span>
                          </div>
                        ) : (h.legacyQuotes.our || h.legacyQuotes.their || h.legacyQuotes.quote) ? (
                          <div className="space-y-0.5 text-ink-600" data-hit-evidence>
                            {h.legacyQuotes.our && <div>我方：{h.legacyQuotes.our}</div>}
                            {h.legacyQuotes.their && <div>对方：{h.legacyQuotes.their}</div>}
                            {h.legacyQuotes.quote && !h.legacyQuotes.our && !h.legacyQuotes.their && <div>{h.legacyQuotes.quote}</div>}
                          </div>
                        ) : (
                          <div className="text-[10.5px] text-ink-500" data-hit-no-evidence>
                            {NO_ELEMENT_EVIDENCE_TEXT}：{NO_ELEMENT_EVIDENCE_HINT}
                          </div>
                        )}
                      </div>
                    ))}
                  </div>
                );
              })()}
              {Object.keys(oDetail.elements).length > 0 && (
                <div className="space-y-1">
                  <div className="text-[11.5px] text-white">{OUR_ELEMENTS_HEADING}</div>
                  <ul className="space-y-0.5 text-[11.5px] text-ink-600">
                    {formatElements(oDetail.elements).map((el, i) => (
                      <li key={i} className="break-words">
                        <span className="text-ink-500">{el.label}：</span>{el.value}
                      </li>
                    ))}
                  </ul>
                </div>
              )}
              {queryLines.length > 0 ? (
                <div className="space-y-1">
                  <div className="text-[11.5px] text-white">检索式</div>
                  <ul className="space-y-1 text-[11.5px] text-ink-600">
                    {queryLines.map((q, i) => (
                      <li key={i} className="break-words">
                        {q.text}
                        {/* W339：同一检索词会发多条变体（search_terms），用一行小字交代，别把整块吃掉 */}
                        {q.variants && (
                          <div className="text-[10.5px] text-ink-500 mt-0.5" data-query-variants>{q.variants}</div>
                        )}
                      </li>
                    ))}
                  </ul>
                </div>
              ) : (
                // 没有检索式（人工标记本来就没跑检索）要明说，不能让区块凭空消失
                <div className="text-[11.5px] text-ink-500">{NO_QUERIES_TEXT}</div>
              )}
            </>
          )}
        </div>
      )}

      {/* 顶部：返回 + 标题 + 状态 + 综合推荐 */}
      <div className="animate-fade-in">
        <button className="btn-ghost !py-1 !px-2.5 text-[12px]" onClick={() => goto('#/inspiration')}>← 返回列表</button>
        <div className="mt-3 flex items-center gap-2.5 flex-wrap min-w-0">
          <h1 className="headline-lg text-[20px] sm:text-[22px] break-words">
            <InspirationRichText text={d.title || '(未命名)'} ctx={richCtx} />
          </h1>
          <StatusChip status={d.status} />
          <span className="chip" style={{ background: 'rgba(var(--brand-600),0.16)', color: 'rgb(var(--brand-300))', border: '1px solid rgba(var(--brand-400),0.35)' }}>
            <span className="badge-dot" style={{ background: 'rgb(var(--brand-400))' }} />
            综合推荐 <span className="tabular-nums">{scoreTotal}</span>
          </span>
        </div>
        <div className="text-[12px] text-ink-500 mt-1.5">
          {d.item_date || '—'} · 推荐类型：{d.recommended_type === 'drama' ? '漫剧优先' : d.recommended_type === 'novel' ? '小说优先' : '—'}
        </div>
      </div>

      {/* 双栏：左 2/3 内容，右 1/3 评分 / 生成信息 / 操作 */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-5 items-start">
        {/* ---------- 左栏 ---------- */}
        <div className="lg:col-span-2 space-y-5 min-w-0">
          <SectionPanel title="选题卡">
            <Row label="工作标题"><InspirationRichText text={d.title} ctx={richCtx} /></Row>
            <Row label="一句话卖点"><InspirationRichText text={d.logline} ctx={richCtx} /></Row>
            <Row label="受众"><InspirationRichText text={`${audienceLabel(d.audience)}${d.audience_detail ? ` · ${d.audience_detail}` : ''}`} ctx={richCtx} /></Row>
            <Row label="题材"><InspirationRichText text={`${d.genre_major || '—'}${d.genre_minor ? ` · ${d.genre_minor}` : ''}`} ctx={richCtx} /></Row>
            <Row label="主题"><InspirationRichText text={d.theme} ctx={richCtx} /></Row>
            <Row label="核心钩子"><InspirationRichText text={d.hook} ctx={richCtx} /></Row>
            <Row label="主角设定">
              {protagonist && Object.keys(protagonist).length > 0 ? (
                <span className="block space-y-0.5">
                  {PROTAGONIST_FIELDS.map(([k, label]) => protagonist[k] ? (
                    <span key={k} className="block"><span className="text-ink-500">{label}：</span><InspirationRichText text={protagonist[k]} ctx={richCtx} /></span>
                  ) : null)}
                  {Object.entries(protagonist)
                    .filter(([k]) => !PROTAGONIST_FIELDS.some(([pk]) => pk === k))
                    .map(([k, v]) => (
                      <span key={k} className="block"><span className="text-ink-500">{k}：</span><InspirationRichText text={v ?? ''} ctx={richCtx} /></span>
                    ))}
                </span>
              ) : '—'}
            </Row>
            <Row label="节奏"><InspirationRichText text={d.rhythm} ctx={richCtx} /></Row>
            <Row label="平台建议"><InspirationRichText text={d.platform_advice} ctx={richCtx} /></Row>
            <Row label="变现建议"><InspirationRichText text={d.monetization_advice} ctx={richCtx} /></Row>
            <Row label="规模建议"><InspirationRichText text={scaleLines.length ? scaleLines.join('\n') : '—'} ctx={richCtx} /></Row>
          </SectionPanel>

          <StoryArcPanel arc={storyArc} ctx={richCtx} />

          <SectionPanel title="小说可执行信息">
            <Row label="受众"><InspirationRichText text={audienceLabel(novelPayload.audience ?? d.audience)} ctx={richCtx} /></Row>
            <Row label="一级题材"><InspirationRichText text={novelPayload.genre || d.genre_major || '—'} ctx={richCtx} /></Row>
            <Row label="细分题材"><InspirationRichText text={novelPayload.subgenre || d.genre_minor || '—'} ctx={richCtx} /></Row>
            <Row label="目标章数">{novelPayload.target_chapters != null ? `${novelPayload.target_chapters} 章` : '—'}</Row>
            <Row label="每章字数">{novelPayload.words_per_chapter != null ? `${Number(novelPayload.words_per_chapter).toLocaleString()} 字` : '—'}</Row>
            <Row label="补充意见"><InspirationRichText text={novelPayload.notes} ctx={richCtx} /></Row>
            <Row label="主题正文">
              {novelPayload.theme
                ? <span className="block surface !p-3 text-[12.5px] leading-6" style={{ borderRadius: 'var(--radius-sm)' }}>
                    <InspirationRichText text={novelPayload.theme} ctx={richCtx} />
                    <span className="block mt-2 text-[10.5px] text-ink-500 tabular-nums">{String(novelPayload.theme).length.toLocaleString()} 字 · 创建时需 200–4000 字</span>
                  </span>
                : '—'}
            </Row>
            <ExtraRows obj={novelPayload} fields={NOVEL_PAYLOAD_PUBLIC_FIELDS}
              knownKeys={['audience', 'genre', 'subgenre', 'theme', 'notes', 'target_chapters', 'words_per_chapter']} ctx={richCtx} />
          </SectionPanel>

          <SectionPanel title="漫剧可执行信息">
            <Row label="受众"><InspirationRichText text={audienceLabel(d.audience)} ctx={richCtx} /></Row>
            <Row label="题材"><InspirationRichText text={`${d.genre_major || '—'}${d.genre_minor ? ` · ${d.genre_minor}` : ''}`} ctx={richCtx} /></Row>
            <Row label="视觉风格"><InspirationRichText text={dramaPayload.style || '2D国漫厚涂'} ctx={richCtx} /></Row>
            <Row label="目标集数">{dramaPayload.episodes_target != null ? `${dramaPayload.episodes_target} 集` : '—'}</Row>
            <Row label="推荐单集时长">
              {dramaPayload.duration_target_sec != null
                ? `${dramaPayload.duration_target_sec} 秒（${(Number(dramaPayload.duration_target_sec) / 60).toFixed(1)} 分钟）`
                : '—'}
              <span className="block text-[10.5px] text-ink-500 mt-0.5">
                推荐值（实际默认 120 秒、上限 120 秒，可在项目设置里手动调大）
              </span>
            </Row>
            <Row label="推荐画幅">
              {dramaPayload.aspect_ratio || '9:16'}
              <span className="block text-[10.5px] text-ink-500 mt-0.5">
                推荐（实际按产品形态固定 9:16）
              </span>
            </Row>
            <Row label="视觉参考"><InspirationRichText text={dramaPayload.visual_refs} ctx={richCtx} /></Row>
            <ExtraRows obj={dramaPayload} fields={DRAMA_PAYLOAD_PUBLIC_FIELDS}
              knownKeys={['style', 'episodes_target', 'duration_target_sec', 'aspect_ratio', 'visual_refs']} ctx={richCtx} />
          </SectionPanel>

          <SectionPanel title={`来源证据（${sources.length}）`}>
            {sources.length === 0 ? (
              <div className="text-[12.5px] text-ink-500 py-2">暂无来源证据</div>
            ) : (
              <div className="space-y-2.5">
                {sources.map((s: any, i: number) => {
                  const cred = credibilityMeta(s.credibility);
                  const credStyle = toneChipStyle(cred.tone);
                  return (
                    <div key={s.id ?? i} className="surface !p-3.5 space-y-1.5" style={{ borderRadius: 'var(--radius-sm)' }}>
                      <div className="flex items-center gap-2 flex-wrap min-w-0">
                        <a href={s.url || '#'} target="_blank" rel="noreferrer"
                          className="text-[13px] font-medium underline underline-offset-2 break-words min-w-0"
                          style={{ color: 'rgb(var(--brand-300))' }}><InspirationRichText text={s.title || '(无标题)'} ctx={richCtx} /></a>
                        <span className="chip-soft chip !py-0.5">{s.source_name ?? s.source ?? '来源'}</span>
                        <span className="chip !py-0.5" style={{ background: credStyle.background, color: credStyle.color }}>
                          <span className="badge-dot" style={{ backgroundColor: credStyle.color }} />{cred.label}
                        </span>
                      </div>
                      <div className="text-[10.5px] text-ink-500 tabular-nums">
                        发布时间：{s.published_at ? formatDateTime(s.published_at) : '—'} · 抓取时间：{s.fetched_at ? formatDateTime(s.fetched_at) : '—'}
                      </div>
                      <div className="text-[12px] text-ink-600 leading-6 break-words">
                        {s.excerpt ? <InspirationRichText text={s.excerpt} ctx={richCtx} /> : '（无摘录）'}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </SectionPanel>
        </div>

        {/* ---------- 右栏（依次：操作 / 评分 / 生成信息） ---------- */}
        <div className="space-y-5 min-w-0">
          {/* 操作区（桌面，置顶） */}
          <div className="glass-panel p-4 sm:p-5 space-y-2.5 animate-fade-in">
            <div className="text-[12.5px] font-semibold text-white mb-1">操作</div>
            {createActions}
            {/* W400：复制为成稿（已解析→实名，未解析保留原占位符）/ 复制为占位符（原样） */}
            <div className="grid grid-cols-2 gap-2" data-copy-actions>
              <button type="button" className="btn-ghost !py-1.5 !px-2 text-[12px]"
                onClick={() => { void copyAs('resolved'); }} data-copy-final>复制为成稿</button>
              <button type="button" className="btn-ghost !py-1.5 !px-2 text-[12px]"
                onClick={() => { void copyAs('raw'); }} data-copy-placeholder>复制为占位符</button>
            </div>
            {copyHint && (
              <div className="text-[11px] text-ink-500 text-right" data-copy-unresolved-hint>{copyHint}</div>
            )}
            {/* R15：确认区展开时原地顶替三个次级操作——它们收起（不可见、不可点），取消 / 提交后恢复。
                红条与确认区都放在面板末尾：面板只向下生长，任何按钮都不会被推动。 */}
            {!confirmOpen && (
              <>
                <button className="btn-ghost w-full" onClick={() => setEditing(true)}>编辑</button>
                <button className="btn-ghost w-full" disabled={!canRegenerate}
                  title={canRegenerate ? undefined : '仅「待评估 / 已采用」状态可重新生成'}
                  onClick={() => setConfirm({
                    title: '重新生成这条灵感？',
                    desc: '将重新采集信号并生成一条新灵感；当前条目会被标记为「已替代」，已创建的项目不受影响。',
                    confirmText: '重新生成', onConfirm: doRegenerate,
                  })}>重新生成</button>
                <button className="btn-ghost w-full" style={{ color: 'rgb(var(--status-error-fg))' }} disabled={!canReject}
                  title={canReject ? undefined : '仅「待评估」状态可淘汰'}
                  onClick={() => setConfirm({
                    title: '淘汰这条灵感？',
                    desc: '淘汰后状态变为「已淘汰」，不再出现在默认筛选中，可随时在列表中查看。',
                    danger: true, confirmText: '淘汰', onConfirm: doReject,
                  })}>淘汰</button>
              </>
            )}
            {gateErrorBar}
            {renderConfirmArea(desktopAreaRef, desktopReasonRef)}
          </div>

          {/* 评分卡：竞争度按全站约定以「蓝海度」正向展示；四项都是模型判断，必须标明 */}
          <SectionPanel title="评分与理由">
            <div className="flex items-end gap-3 mb-3">
              <span className="headline-lg text-[30px] tabular-nums leading-none">{scoreTotal}</span>
              <span className="text-[11px] text-ink-500 pb-0.5">综合推荐分（0–100）</span>
            </div>
            <Bar percent={scoreTotal} />
            <div className="text-[11px] text-ink-500 mt-2">{SCORE_MODEL_NOTE}</div>
            {d.score_reason && (
              <div className="text-[12.5px] text-ink-600 leading-6 mt-2.5">
                <InspirationRichText text={d.score_reason} ctx={richCtx} />
              </div>
            )}
            <div className="mt-4 space-y-3">
              {([
                ['热度', Number(d.score_heat ?? 0)],
                ['蓝海度', blueOcean(d.score_competition)],
                ['供给缺口', Number(d.score_gap ?? 0)],
                ['可执行性', Number(d.score_feasibility ?? 0)],
              ] as [string, number][]).map(([label, v]) => (
                <div key={label}>
                  <div className="flex items-center justify-between text-[11.5px] mb-1">
                    <span className="text-ink-600">
                      {label === '蓝海度' ? <>蓝海度 <HelpTip title="蓝海度是什么">竞争度是反向指标（越高越红海）。蓝海度 = 100 − 竞争度，越高越好；全站统一以蓝海度展示，不直接显示竞争度原始分。</HelpTip></>
                        : label === '供给缺口' ? <>供给缺口 <HelpTip title="供给缺口是什么">{SCORE_GAP_TIP}</HelpTip></>
                        : label}
                    </span>
                    <span className="text-ink-700 tabular-nums">{v}</span>
                  </div>
                  <Bar percent={v} />
                </div>
              ))}
            </div>
          </SectionPanel>

          {/* 生成信息 */}
          <SectionPanel title="生成信息">
            <Row label="Run ID"><span className="font-mono text-[11.5px] break-all">{String(d.run_id ?? '—')}</span></Row>
            <Row label="生成时间">{d.created_at ? formatDateTime(d.created_at) : '—'}</Row>
            <Row label="模型名">{d.llm_model ?? d.model ?? '—'}</Row>
            <Row label="Prompt 版本">{d.prompt_version ?? '—'}</Row>
            <Row label="触发方式">{triggerLabel(runInfo?.trigger ?? d.trigger)}</Row>
            {d.regenerated_from_id != null && (
              <Row label="替代自">
                <a className="underline underline-offset-2" style={{ color: 'rgb(var(--brand-300))' }}
                  href={`#/inspiration/${d.regenerated_from_id}`}>灵感 #{d.regenerated_from_id}</a>
              </Row>
            )}
            <InferenceNotesDetails notes={inferenceNotes} ctx={richCtx} />
          </SectionPanel>
        </div>
      </div>

      {/* 移动端：操作按钮吸底（R16：根因已在 keyframe 修好，这里留在 main 里即可相对视口定位） */}
      <div className="fixed bottom-0 inset-x-0 z-40 lg:hidden"
        style={{ background: 'rgb(var(--ink-50))', borderTop: '1px solid rgb(var(--ink-300))' }}>
        <div className="px-4 py-2.5 max-w-[1280px] mx-auto space-y-2">
          {gateErrorBar}
          {/* R15：确认区放在按钮行之前——吸底栏贴底生长，按钮行始终留在原位，不会被顶上去 */}
          {renderConfirmArea(null, stickyReasonRef)}
          <div className="flex items-center gap-2">
          {createActionsCompact}
          <button className="btn-ghost shrink-0 !px-3" onClick={() => setEditing(true)}>编辑</button>
          <div className="relative shrink-0">
            <button className="btn-ghost !px-3" aria-label="更多操作"
              onClick={() => setMobileMenuOpen(v => !v)}>⋯</button>
            {mobileMenuOpen && (
              <>
                <div className="fixed inset-0 z-40" onClick={() => setMobileMenuOpen(false)} />
                <div className="absolute right-0 bottom-full mb-1.5 z-50 min-w-[150px] p-1.5 animate-scale-in shadow-[0_20px_50px_-16px_rgba(0,0,0,0.85)]"
                  style={{ background: 'rgb(var(--ink-100))', border: '1px solid rgb(var(--ink-300))', borderRadius: 'var(--radius-md)' }}>
                  <button type="button" className="w-full text-left px-3 py-2 text-[13px] transition-colors hover:bg-ink-200 disabled:opacity-40"
                    style={{ borderRadius: 'var(--radius-xs)', color: 'rgb(var(--ink-800))' }}
                    onClick={() => { setMobileMenuOpen(false); void copyAs('resolved'); }} data-mobile-copy-final>复制为成稿</button>
                  <button type="button" className="w-full text-left px-3 py-2 text-[13px] transition-colors hover:bg-ink-200 disabled:opacity-40"
                    style={{ borderRadius: 'var(--radius-xs)', color: 'rgb(var(--ink-800))' }}
                    onClick={() => { setMobileMenuOpen(false); void copyAs('raw'); }} data-mobile-copy-placeholder>复制为占位符</button>
                  <button type="button" className="w-full text-left px-3 py-2 text-[13px] transition-colors hover:bg-ink-200 disabled:opacity-40"
                    style={{ borderRadius: 'var(--radius-xs)', color: 'rgb(var(--ink-800))' }}
                    disabled={!canRegenerate}
                    onClick={() => { setMobileMenuOpen(false); setConfirm({
                      title: '重新生成这条灵感？',
                      desc: '将重新采集信号并生成一条新灵感；当前条目会被标记为「已替代」，已创建的项目不受影响。',
                      confirmText: '重新生成', onConfirm: doRegenerate,
                    }); }}>重新生成</button>
                  <button type="button" className="w-full text-left px-3 py-2 text-[13px] transition-colors hover:bg-ink-200 disabled:opacity-40"
                    style={{ borderRadius: 'var(--radius-xs)', color: 'rgb(var(--status-error-fg))' }}
                    disabled={!canReject}
                    onClick={() => { setMobileMenuOpen(false); setConfirm({
                      title: '淘汰这条灵感？',
                      desc: '淘汰后状态变为「已淘汰」，不再出现在默认筛选中，可随时在列表中查看。',
                      danger: true, confirmText: '淘汰', onConfirm: doReject,
                    }); }}>淘汰</button>
                </div>
              </>
            )}
          </div>
          </div>
        </div>
      </div>

      {/* 编辑弹窗 */}
      {editing && (
        <EditInspirationDialog
          item={d}
          ledgerMap={ledgerMap}
          onClose={() => setEditing(false)}
          push={push}
          onSaved={() => { setEditing(false); load(); notifyInspirationRefreshed(); }}
        />
      )}

      {/* 补全后创建（复用 CreateNovelDialog 表单与校验，提交走 inspiration create + overrides） */}
      <CreateNovelDialog
        open={!!prefill}
        onClose={() => setPrefill(null)}
        onCreated={() => setPrefill(null)}
        dialogTitle="补全后创建小说"
        submitLabel="创建小说项目"
        prefill={{
          audience: (['male', 'female'].includes(novelPayload.audience) ? novelPayload.audience : d.audience) as 'male' | 'female' | undefined,
          genre: novelPayload.genre || d.genre_major,
          subgenre: novelPayload.subgenre || d.genre_minor,
          // W400：预填走同一渲染器（已解析→实名；未解析→语义标签，绝不留 {{...}}）
          theme: prefillTheme,
          notes: prefillNotes,
          target_chapters: Number(novelPayload.target_chapters ?? 20) || 20,
          words_per_chapter: Number(novelPayload.words_per_chapter ?? 2500) || 2500,
        }}
        customSubmit={async (values) => {
          const theme = String(values.theme || '');
          if (theme.length < 200) {
            throw new Error(`主题需 200–4000 字，当前 ${theme.length} 字`);
          }
          if (theme.length > 4000) {
            throw new Error(`主题需 200–4000 字，当前 ${theme.length} 字`);
          }
          const overrides: Record<string, unknown> = {
            theme, notes: values.notes || '',
            genre: values.genre, subgenre: values.subgenre,
            audience: values.audience, target_chapters: values.target_chapters,
            words_per_chapter: values.words_per_chapter,
          };
          let r;
          try {
            r = await api.inspirationCreate(id, { target_type: 'novel', overrides });
          } catch (e) {
            // W273：建项目中途失败（后端已回滚）→ 弹窗里显示固定中文文案；其它错误原样上抛
            const failure = parseCreateFailure((e as any)?.body);
            if (failure.hit) throw new Error(`${failure.text}（${failure.code}）`);
            throw e;
          }
          push('success', '小说项目已创建', r.project_id ? `项目 ${r.project_id}` : undefined);
          notifyInspirationRefreshed();
          if (r.redirect) goto(r.redirect);
          else load();
        }}
      />

      {/* W400：占位符 chip 的选名弹层（portal 挂 body；窄屏底部抽屉） */}
      {slotPopover && (
        <NameSlotPopover
          ownerId={id}
          spec={slotPopover.spec}
          entry={ledgerMap[slotPopover.spec.slot] || null}
          anchor={slotPopover.anchor}
          narrow={slotPopover.narrow}
          onClose={() => setSlotPopover(null)}
          onEntry={(entry: NameLedgerEntry) => {
            setLedgerMap(prev => upsertLedgerEntry(prev, entry));
            setLedgerError('');
          }}
          push={push}
        />
      )}

      {/* 确认弹窗（portal 挂 body：design-language §3.7 硬规则） */}
      {confirm && typeof document !== 'undefined' && createPortal(
        <div className="fixed inset-0 z-[80] grid place-items-center p-4" style={{ background: 'rgba(0,0,0,0.55)' }}
          onMouseDown={() => setConfirm(null)}>
          <div className="bg-ink-100 border border-ink-300 w-full max-w-[420px] p-5 animate-scale-in"
            style={{ borderRadius: 'var(--radius-lg)' }} onMouseDown={e => e.stopPropagation()}>
            <div className="text-[15px] font-semibold text-white">{confirm.title}</div>
            <div className="text-[13px] text-ink-500 mt-2 leading-relaxed">{confirm.desc}</div>
            <div className="flex justify-end gap-2 mt-5">
              <button className="btn-ghost" onClick={() => setConfirm(null)}>取消</button>
              <button className={confirm.danger ? 'btn-danger' : 'btn-primary'} onClick={() => { const c = confirm; setConfirm(null); c.onConfirm(); }}>
                {confirm.confirmText}
              </button>
            </div>
          </div>
        </div>,
        document.body
      )}
    </div>
  );
}

/* ============================ 编辑弹窗（§5.2 编辑） ============================ */
function EditFieldError({ field, message }: { field: string; message?: string }) {
  if (!message) return null;
  return (
    <div className="mt-1.5 text-[11px] leading-snug" role="alert" data-field-error={field}
      style={{ color: 'rgb(var(--status-error-fg))' }}>{message}</div>
  );
}

function tryJsonObject(text: string): Record<string, any> | null {
  if (!text.trim()) return {};
  try {
    const p = JSON.parse(text);
    return p && typeof p === 'object' && !Array.isArray(p) ? p : null;
  } catch { return null; }
}

function EditInspirationDialog({ item, ledgerMap, onClose, push, onSaved }: {
  item: Record<string, any>;
  ledgerMap: LedgerMap;
  onClose: () => void;
  push: (t: Toast['type'], title: string, desc?: string) => void;
  onSaved: () => void;
}) {
  const novelPayload = asJson(item.novel_payload_json ?? item.novel_payload);
  const dramaPayload = asJson(item.drama_payload_json ?? item.drama_payload);
  const protagonist = asJson(item.protagonist_json);

  const [title, setTitle] = useState(String(item.title || ''));
  const [logline, setLogline] = useState(String(item.logline || ''));
  const [audience, setAudience] = useState<'male' | 'female'>(item.audience === 'female' ? 'female' : 'male');
  const [genreMajor, setGenreMajor] = useState(() => genreMajorSafe(item.genre_major));
  const [genreMinor, setGenreMinor] = useState(() => {
    const m = String(item.genre_minor || '');
    return subsOf(genreMajorSafe(item.genre_major)).includes(m) ? m : subsOf(genreMajorSafe(item.genre_major))[0];
  });
  const [theme, setTheme] = useState(String(item.theme || ''));
  const [hook, setHook] = useState(String(item.hook || ''));
  const [protagFields, setProtagFields] = useState<Record<string, string>>(() => ({
    identity: String(protagonist.identity ?? ''),
    desire: String(protagonist.desire ?? ''),
    obstacle: String(protagonist.obstacle ?? ''),
    golden_finger: String(protagonist.golden_finger ?? ''),
  }));
  const [rhythm, setRhythm] = useState(String(item.rhythm || ''));
  const [platformAdvice, setPlatformAdvice] = useState(String(item.platform_advice || ''));
  const [monetizationAdvice, setMonetizationAdvice] = useState(String(item.monetization_advice || ''));
  const [novelJson, setNovelJson] = useState(() => JSON.stringify(novelPayload, null, 2));
  const [dramaJson, setDramaJson] = useState(() => JSON.stringify(dramaPayload, null, 2));
  const [error, setError] = useState('');
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});
  const [removalPending, setRemovalPending] = useState<null | { slots: string[] }>(null);
  const [busy, setBusy] = useState(false);

  const minorOptions = subsOf(genreMajor);
  const slots = useMemo(() => normalizeNameSlots(item.name_slots), [item.name_slots]);
  const slotsEnabled = slots !== null;
  const declaredSlots = useMemo(() => (slots ?? []).map(s => s.slot), [slots]);

  // W427：当前编辑内容里出现的占位符 → token + 可读标签 + 出现字段（含 payload 嵌套文本）
  const placeholderGuide = useMemo(() => {
    if (!slotsEnabled || !slots || !slots.length) return [];
    return collectPlaceholderGuide([
      { label: '工作标题', value: title },
      { label: '一句话卖点', value: logline },
      { label: '主题', value: theme },
      { label: '核心钩子', value: hook },
      { label: '主角设定·身份', value: protagFields.identity ?? '' },
      { label: '主角设定·欲望', value: protagFields.desire ?? '' },
      { label: '主角设定·阻碍', value: protagFields.obstacle ?? '' },
      { label: '主角设定·金手指', value: protagFields.golden_finger ?? '' },
      { label: '节奏', value: rhythm },
      { label: '平台建议', value: platformAdvice },
      { label: '变现建议', value: monetizationAdvice },
      { label: '小说 payload', value: tryJsonObject(novelJson) ?? novelJson },
      { label: '漫剧 payload', value: tryJsonObject(dramaJson) ?? dramaJson },
    ], slots, ledgerMap);
  }, [slotsEnabled, slots, ledgerMap, title, logline, theme, hook, protagFields, rhythm,
    platformAdvice, monetizationAdvice, novelJson, dramaJson]);

  const pendingRemovalItems = useMemo(
    () => (removalPending ? describePlaceholderSlots(removalPending.slots, slots, ledgerMap) : []),
    [removalPending, slots, ledgerMap],
  );

  // 任何字段改动都作废上一次删除确认，避免确认内容与当前文本不一致
  useEffect(() => {
    setRemovalPending(prev => (prev ? null : prev));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [title, logline, theme, hook, protagFields, rhythm, platformAdvice, monetizationAdvice, novelJson, dramaJson]);

  const clearFieldError = (key: string) => setFieldErrors(prev => {
    if (!(key in prev)) return prev;
    const next = { ...prev };
    delete next[key];
    return next;
  });

  useEffect(() => {
    if (!minorOptions.includes(genreMinor)) setGenreMinor(minorOptions[0]);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [genreMajor]);

  const pickMajor = (name: string) => {
    const hit = NOVEL_GENRES.find(g => g.name === name);
    if (!hit) return;
    setGenreMajor(hit.name);
    setGenreMinor(hit.subs[0]);
  };

  const save = async () => {
    setError('');
    setFieldErrors({});
    if (!title.trim()) { setError('请填写工作标题。'); return; }
    if (!logline.trim()) { setError('请填写一句话卖点。'); return; }
    let novelObj: any, dramaObj: any;
    try { novelObj = novelJson.trim() ? JSON.parse(novelJson) : {}; }
    catch (e: any) { setError(`小说 payload JSON 格式错误：${String(e?.message || e)}`); return; }
    try { dramaObj = dramaJson.trim() ? JSON.parse(dramaJson) : {}; }
    catch (e: any) { setError(`漫剧 payload JSON 格式错误：${String(e?.message || e)}`); return; }
    if (!novelObj || typeof novelObj !== 'object' || Array.isArray(novelObj)) { setError('小说 payload 必须是 JSON 对象。'); return; }
    if (!dramaObj || typeof dramaObj !== 'object' || Array.isArray(dramaObj)) { setError('漫剧 payload 必须是 JSON 对象。'); return; }

    // protagonist：保留原对象中可能的附加键
    const protag = { ...protagonist };
    for (const [k] of PROTAGONIST_FIELDS) protag[k] = protagFields[k] ?? '';

    // W427：新条目（name_slots 非 null）保存前做占位符语法/声明校验与删除确认；
    // 旧条目（name_slots=null）保持原行为（后端 W402 同样跳过旧行）。
    if (slotsEnabled) {
      const errs: Record<string, string> = {};
      const scanInto = (key: string, text: unknown, forbidPlaceholders = false) => {
        const msgs = scanPlaceholderField(text, { declaredSlots, forbidPlaceholders });
        if (msgs.length) errs[key] = msgs.join('；');
      };
      scanInto('title', title, true);
      scanInto('logline', logline);
      scanInto('theme', theme);
      scanInto('hook', hook);
      for (const [k] of PROTAGONIST_FIELDS) scanInto(`protagonist.${k}`, protag[k] ?? '');
      const extraProtag: Record<string, unknown> = {};
      for (const [k, v] of Object.entries(protag)) {
        if (!PROTAGONIST_FIELDS.some(([pk]) => pk === k)) extraProtag[k] = v;
      }
      const extraProtagMsgs: string[] = [];
      for (const t of collectNestedTextValues(extraProtag)) {
        const msgs = scanPlaceholderField(t.value, { declaredSlots });
        if (msgs.length) extraProtagMsgs.push(`${t.label}：${msgs.join('；')}`);
      }
      if (extraProtagMsgs.length) errs['protagonist_extra'] = extraProtagMsgs.join('；');
      scanInto('rhythm', rhythm);
      scanInto('platform_advice', platformAdvice);
      scanInto('monetization_advice', monetizationAdvice);
      const scanPayload = (key: string, rootLabel: string, obj: Record<string, unknown>) => {
        const msgs: string[] = [];
        for (const t of collectNestedTextValues(obj)) {
          const sub = scanPlaceholderField(t.value, { declaredSlots });
          if (sub.length) msgs.push(`${rootLabel}${t.label ? `「${t.label}」` : ''}：${sub.join('；')}`);
        }
        if (msgs.length) errs[key] = msgs.join('；');
      };
      scanPayload('novel_payload', '小说 payload', novelObj);
      scanPayload('drama_payload', '漫剧 payload', dramaObj);

      if (Object.keys(errs).length) {
        setFieldErrors(errs);
        setError('占位符格式有误，请按字段下方的提示修正后再保存。');
        return;
      }

      const currentView = {
        title, logline, theme, hook, rhythm,
        platform_advice: platformAdvice,
        monetization_advice: monetizationAdvice,
        protagonist_json: protag,
        novel_payload: novelObj,
        drama_payload: dramaObj,
      };
      const removed = removedPlaceholderSlots(item, inspirationPlaceholderSlots(currentView));
      const confirmed = !!removalPending && removalPending.slots.join(',') === removed.join(',');
      if (removed.length && !confirmed) {
        setRemovalPending({ slots: removed });
        return;
      }
    }

    setBusy(true);
    try {
      await api.inspirationPatch(item.id, {
        title: title.trim(), logline: logline.trim(), audience,
        genre_major: genreMajor, genre_minor: genreMinor,
        theme, hook, protagonist_json: protag,
        rhythm, platform_advice: platformAdvice, monetization_advice: monetizationAdvice,
        novel_payload_json: novelObj, drama_payload_json: dramaObj,
      });
      push('success', '灵感已保存');
      onSaved();
    } catch (e: any) {
      setError(errMsg(e));
    } finally { setBusy(false); }
  };

  const audChip = (active: boolean) => ({
    borderRadius: 'var(--radius-sm)',
    background: active ? 'rgba(var(--brand-600),0.9)' : 'rgb(var(--ink-200))',
    color: active ? 'rgb(var(--color-white))' : 'rgb(var(--ink-700))',
    border: `1px solid ${active ? 'rgba(var(--brand-400),0.7)' : 'rgb(var(--ink-300))'}`,
  });

  const fieldLabel = 'block text-[12px] font-medium text-white mb-1.5';

  // portal 挂 body：design-language §3.7 硬规则。页面 <main> 上的 animate-fade-in
  // 会保留 transform，使内部 position:fixed 相对 main 而非视口定位，弹窗必须绕开它。
  if (typeof document === 'undefined') return null;
  return createPortal(
    <div className="fixed inset-0 z-[70] grid place-items-center p-4" style={{ background: 'rgba(0,0,0,0.72)' }}
      onMouseDown={() => { if (!busy) onClose(); }}>
      <div className="bg-ink-100 border border-ink-300 w-full max-w-[760px] max-h-[93vh] overflow-hidden flex flex-col animate-scale-in shadow-[0_30px_80px_-20px_rgba(0,0,0,0.9)]"
        style={{ borderRadius: 'var(--radius-md)' }}
        onMouseDown={e => e.stopPropagation()} role="dialog" aria-modal="true" aria-label="编辑灵感">
        {/* 标题栏 */}
        <div className="relative shrink-0 px-5 py-3.5 flex items-center justify-between"
          style={{ borderBottom: '1px solid rgb(var(--ink-300))', background: 'rgb(var(--ink-50))' }}>
          <h3 className="text-[15px] font-semibold text-white">编辑灵感</h3>
          <button type="button" onClick={onClose} disabled={busy} aria-label="关闭"
            className="w-7 h-7 grid place-items-center transition-all text-ink-600 hover:text-ink-900 hover:bg-ink-200"
            style={{ borderRadius: 'var(--radius-xs)' }}>
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><line x1="18" y1="6" x2="6" y2="18" /><line x1="6" y1="6" x2="18" y2="18" /></svg>
          </button>
        </div>

        {/* 内容 */}
        <div className="flex-1 min-h-0 overflow-y-auto px-5 py-4 space-y-4">
          {slotsEnabled && slots && slots.length > 0 && (
            <div className="rounded-lg px-3 py-2 text-[11px] leading-relaxed"
              style={{ background: 'rgb(var(--ink-50))', border: '1px solid rgb(var(--ink-300))' }}
              data-edit-placeholder-guide>
              <div className="text-[12px] font-medium text-white mb-1">占位符保护</div>
              <div className="text-ink-500 mb-2">
                本灵感用占位符表示待起名对象，起名后会自动替换为真实名称。请保留双花括号写法（如 <code className="text-ink-800">{'{{P1}}'}</code>），不要改成小写、单个花括号或删掉一半，否则保存会被拦下。
              </div>
              {placeholderGuide.length > 0 ? (
                <ul className="space-y-1">
                  {placeholderGuide.map(g => (
                    <li key={g.slot} className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5"
                      data-edit-placeholder={g.slot} title={g.tooltip}>
                      <code className="px-1 py-0.5 text-[11px] shrink-0"
                        style={{ background: 'rgb(var(--ink-200))', borderRadius: 'var(--radius-xs)', color: 'rgb(var(--ink-900))' }}>
                        {g.token}
                      </code>
                      <span style={{ color: 'rgb(var(--ink-800))' }}>{g.label}</span>
                      {g.fields.length > 0 && (
                        <span className="text-ink-500 break-words">出现于：{g.fields.join('、')}</span>
                      )}
                    </li>
                  ))}
                </ul>
              ) : (
                <div className="text-ink-500">当前文本中没有占位符。</div>
              )}
            </div>
          )}

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <div>
              <label className={fieldLabel}>工作标题</label>
              <input className="input" value={title} onChange={e => { setTitle(e.target.value); clearFieldError('title'); }}
                maxLength={256} aria-invalid={fieldErrors.title ? true : undefined} />
              <EditFieldError field="title" message={fieldErrors.title} />
            </div>
            <div>
              <label className={fieldLabel}>一句话卖点（logline）</label>
              <input className="input" value={logline} onChange={e => { setLogline(e.target.value); clearFieldError('logline'); }}
                maxLength={512} aria-invalid={fieldErrors.logline ? true : undefined} />
              <EditFieldError field="logline" message={fieldErrors.logline} />
            </div>
          </div>

          <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
            <div>
              <div className={fieldLabel}>受众</div>
              <div className="flex gap-2">
                {(['male', 'female'] as const).map(a => (
                  <button key={a} type="button" className="px-3 py-1.5 text-[12px] transition-all" style={audChip(audience === a)}
                    onClick={() => setAudience(a)} disabled={busy}>{audienceLabel(a)}</button>
                ))}
              </div>
            </div>
            <div>
              <label className={fieldLabel}>题材大类</label>
              <select className="input" value={genreMajor} onChange={e => pickMajor(e.target.value)} disabled={busy}>
                {NOVEL_GENRES.map(g => <option key={g.name} value={g.name}>{g.name}</option>)}
              </select>
            </div>
            <div className="col-span-2">
              <label className={fieldLabel}>细分题材</label>
              <select className="input" value={genreMinor} onChange={e => setGenreMinor(e.target.value)} disabled={busy}>
                {minorOptions.map(s => <option key={s} value={s}>{s}</option>)}
              </select>
            </div>
          </div>

          <div>
            <label className={fieldLabel}>主题（核心情绪价值）</label>
            <textarea className="textarea w-full !min-h-[80px] text-[12.5px]" value={theme} maxLength={2048}
              onChange={e => { setTheme(e.target.value); clearFieldError('theme'); }}
              aria-invalid={fieldErrors.theme ? true : undefined} />
            <EditFieldError field="theme" message={fieldErrors.theme} />
          </div>
          <div>
            <label className={fieldLabel}>核心钩子（前 3 秒 / 前三章）</label>
            <textarea className="textarea w-full !min-h-[64px] text-[12.5px]" value={hook} maxLength={1024}
              onChange={e => { setHook(e.target.value); clearFieldError('hook'); }}
              aria-invalid={fieldErrors.hook ? true : undefined} />
            <EditFieldError field="hook" message={fieldErrors.hook} />
          </div>

          <div>
            <div className={fieldLabel}>主角设定</div>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              {PROTAGONIST_FIELDS.map(([k, label]) => (
                <div key={k}>
                  <label className="block text-[11px] text-ink-500 mb-1">{label}</label>
                  <input className="input !py-2 text-[12.5px]" value={protagFields[k] ?? ''}
                    onChange={e => {
                      setProtagFields(f => ({ ...f, [k]: e.target.value }));
                      clearFieldError(`protagonist.${k}`);
                      clearFieldError('protagonist_extra');
                    }} maxLength={256} aria-invalid={fieldErrors[`protagonist.${k}`] ? true : undefined} />
                  <EditFieldError field={`protagonist.${k}`} message={fieldErrors[`protagonist.${k}`]} />
                </div>
              ))}
            </div>
            <EditFieldError field="protagonist_extra" message={fieldErrors.protagonist_extra} />
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <div>
              <label className={fieldLabel}>节奏（爽点 / 反转密度）</label>
              <input className="input" value={rhythm} onChange={e => { setRhythm(e.target.value); clearFieldError('rhythm'); }}
                maxLength={512} aria-invalid={fieldErrors.rhythm ? true : undefined} />
              <EditFieldError field="rhythm" message={fieldErrors.rhythm} />
            </div>
            <div>
              <label className={fieldLabel}>平台建议</label>
              <input className="input" value={platformAdvice} onChange={e => { setPlatformAdvice(e.target.value); clearFieldError('platform_advice'); }}
                maxLength={512} aria-invalid={fieldErrors.platform_advice ? true : undefined} />
              <EditFieldError field="platform_advice" message={fieldErrors.platform_advice} />
            </div>
          </div>
          <div>
            <label className={fieldLabel}>变现建议</label>
            <input className="input" value={monetizationAdvice} onChange={e => { setMonetizationAdvice(e.target.value); clearFieldError('monetization_advice'); }}
              maxLength={512} aria-invalid={fieldErrors.monetization_advice ? true : undefined} />
            <EditFieldError field="monetization_advice" message={fieldErrors.monetization_advice} />
          </div>

          <div>
            <label className={fieldLabel}>小说 payload（JSON，一键创建小说时使用）</label>
            <textarea className="textarea w-full !min-h-[120px] font-mono text-[11.5px] leading-5" value={novelJson}
              onChange={e => { setNovelJson(e.target.value); clearFieldError('novel_payload'); }}
              spellCheck={false} aria-invalid={fieldErrors.novel_payload ? true : undefined} />
            <EditFieldError field="novel_payload" message={fieldErrors.novel_payload} />
          </div>
          <div>
            <label className={fieldLabel}>漫剧 payload（JSON，一键创建漫剧时使用）</label>
            <textarea className="textarea w-full !min-h-[120px] font-mono text-[11.5px] leading-5" value={dramaJson}
              onChange={e => { setDramaJson(e.target.value); clearFieldError('drama_payload'); }}
              spellCheck={false} aria-invalid={fieldErrors.drama_payload ? true : undefined} />
            <EditFieldError field="drama_payload" message={fieldErrors.drama_payload} />
          </div>

          <div className="rounded-lg px-3 py-2 text-[11px] leading-relaxed"
            style={{ background: 'rgb(var(--ink-50))', border: '1px solid rgb(var(--ink-300))', color: 'rgb(var(--ink-500))' }}>
            推荐类型、评分、来源证据不可编辑；公共字段与两套 payload 中的受众/题材不自动联动，一键创建以 payload 为准。
          </div>

          {error && (
            <div className="rounded-lg px-3 py-2 text-[12px]"
              style={{ background: 'rgba(var(--status-error-bg),0.1)', border: '1px solid rgba(var(--status-error-bg),0.3)', color: 'rgb(var(--status-error-fg))' }}>
              {error}
            </div>
          )}
        </div>

        {/* W427：删除原有占位符的二次确认（第一次点保存只提示，不落库） */}
        {removalPending && (
          <div className="shrink-0 px-5 py-2.5 text-[11.5px] leading-relaxed" role="alert" data-removal-confirm
            style={{ background: 'rgba(var(--status-warn-bg),0.12)', borderTop: '1px solid rgba(var(--status-warn-bg),0.4)', color: 'rgb(var(--status-warn-fg))' }}>
            <div className="font-medium text-[12px]">
              将移除占位符：{pendingRemovalItems.map(it => `${it.token}（${it.label}）`).join('、')}
            </div>
            <div className="mt-1 text-ink-500">
              继续保存会同时从槽位清单里移除这些槽位，已选的名字不再用于本灵感；其余修改照常保存。若想保留，请点「返回修改」并把占位符加回文本。
            </div>
          </div>
        )}

        {/* 底部操作栏 */}
        <div className="shrink-0 px-5 py-3 flex items-center justify-between gap-3"
          style={{ borderTop: '1px solid rgb(var(--ink-300))', background: 'rgb(var(--ink-50))' }}>
          <span className="hidden sm:inline text-[10.5px] text-ink-500">题材判错可直接改受众/题材，无需重新生成</span>
          <div className="flex items-center gap-2 ml-auto shrink-0">
            <button type="button" className="btn-ghost whitespace-nowrap" disabled={busy}
              onClick={() => { if (removalPending) setRemovalPending(null); else onClose(); }}>
              {removalPending ? '返回修改' : '取消'}
            </button>
            <button type="button" className="btn-primary whitespace-nowrap" disabled={busy} onClick={save} data-edit-save>
              {busy ? '保存中…' : removalPending ? '确认移除并保存' : '保存'}
            </button>
          </div>
        </div>
      </div>
    </div>,
    document.body
  );
}

function genreMajorSafe(v: any): string {
  const g = String(v || '');
  return NOVEL_GENRES.some(x => x.name === g) ? g : NOVEL_GENRES[0].name;
}
