'use client';

import { useCallback, useEffect, useRef, useState, type CSSProperties, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { api, errToLog, downloadAuthed } from '@/lib/api';
import { relativeTime } from '@/lib/time';
import CreateNovelDialog from '@/components/CreateNovelDialog';
import NovelNamesTab from '@/components/NovelNamesTab';
import NovelNameText, { NovelJobNameText } from '@/components/NovelNameText';
import { useNovelNames } from '@/lib/useNovelNames';
import {
  novelNamesAction, novelStageButtonLabel, normalizeNovelReroll,
  novelNamesStepView,
  novelNameErrorText, novelRerollNoChangeReason, novelRerollNotice, novelRerollChangesDiffer,
  novelRerollConfirmedOk, novelRerollLockedText, novelRerollUnsupportedText, novelRerollFailedText,
  novelRerollImpactMessage, NOVEL_REROLL_NO_CHANGE_TEXT,
} from '@/lib/novelNames';
import { dramaTextHasToken } from '@/lib/dramaNames';
import type { NovelNamesResp, NovelRerollView, NovelNamesStepView } from '@/lib/novelNames';

/* ============================================================
   AI 小说创作 · 工作台（对齐平台设计体系）
   ============================================================ */

function goto(hash: string) {
  if (typeof window !== 'undefined') window.location.hash = hash;
}
function errMsg(e: unknown): string {
  return String((errToLog(e) as any)?.message || e || '未知错误').replace(/^HTTP \d+:\s*/, '');
}

const NOVEL_STATUS: Record<string, { label: string; bg: string; color: string; pulse?: boolean }> = {
  draft: { label: '草稿', bg: 'rgba(var(--status-muted-bg),0.12)', color: 'rgb(var(--status-muted-fg))' },
  running: { label: '生成中', bg: 'rgba(var(--status-synth-bg),0.14)', color: 'rgb(var(--status-synth-fg))', pulse: true },
  in_review: { label: '自动返修', bg: 'rgba(var(--status-warn-bg),0.14)', color: 'rgb(var(--status-warn-fg))' },
  ready: { label: '已就绪', bg: 'rgba(var(--status-ready-bg),0.12)', color: 'rgb(var(--status-ready-fg))' },
  building: { label: '已完成', bg: 'rgba(var(--status-ready-bg),0.12)', color: 'rgb(var(--status-ready-fg))' },
  published: { label: '已发布', bg: 'rgba(var(--status-success-bg),0.12)', color: 'rgb(var(--status-success-fg))' },
  failed: { label: '失败', bg: 'rgba(var(--status-error-bg),0.12)', color: 'rgb(var(--status-error-fg))' },
  blocked: { label: '已熔断', bg: 'rgba(var(--status-error-bg),0.12)', color: 'rgb(var(--status-error-fg))' },
  cancelled: { label: '已取消', bg: 'rgba(var(--status-muted-bg),0.12)', color: 'rgb(var(--status-muted-fg))' },
  paused: { label: '已暂停', bg: 'rgba(var(--status-warn-bg),0.14)', color: 'rgb(var(--status-warn-fg))' },
  final: { label: '已定稿', bg: 'rgba(var(--status-ready-bg),0.12)', color: 'rgb(var(--status-ready-fg))' },
  revising: { label: '返修中', bg: 'rgba(var(--status-synth-bg),0.14)', color: 'rgb(var(--status-synth-fg))', pulse: true },
  needs_human: { label: '自动返修中', bg: 'rgba(var(--status-warn-bg),0.14)', color: 'rgb(var(--status-warn-fg))' },
};

function NovelStatusBadge({ status, label }: { status: string; label?: string }) {
  const d = NOVEL_STATUS[status] ?? NOVEL_STATUS.draft;
  return (
    <span className={`chip ${d.pulse ? 'animate-pulse-soft' : ''}`} style={{ background: d.bg, color: d.color }} title={label || d.label}>
      <span className="badge-dot" style={{ backgroundColor: d.color }} />
      {label || d.label}
    </span>
  );
}

// 质检维度中文化
const DIM_LABEL: Record<string, string> = {
  overall: '综合', consistency: '一致性', character: '人设一致性', plot: '情节推进',
  world: '世界观', readability: '可读性', hook: '章末钩子', logic: '逻辑', style: '文风', pacing: '节奏', title: '章节标题',
  ai_flavor: 'AI 味', word_count_compliance: '字数达标', word_count: '字数',
};
const ISSUE_LABEL: Record<string, string> = {
  placeholder: '占位符/未完成', truncation: '章节截断', ai_flavor: 'AI 味过重',
  qa_error: '质检异常', consistency: '一致性', character: '人设', plot: '情节', world: '世界观',
  readability: '可读性', hook: '章末钩子', logic: '逻辑', repetition: '重复', pacing: '节奏', title: '章节标题',
};
function dimLabel(k: string) { return DIM_LABEL[k] || k; }
function issueLabel(k: string) { return ISSUE_LABEL[k] || k; }
function verdictMeta(v?: string | null) {
  if (v === 'pass') return { label: '通过', bg: 'rgba(var(--status-success-bg),0.12)', color: 'rgb(var(--status-success-fg))' };
  if (v === 'revise') return { label: '需返修', bg: 'rgba(var(--status-warn-bg),0.14)', color: 'rgb(var(--status-warn-fg))' };
  if (v === 'needs_human') return { label: '自动返修', bg: 'rgba(var(--status-warn-bg),0.14)', color: 'rgb(var(--status-warn-fg))' };
  return { label: '未质检', bg: 'rgba(var(--status-muted-bg),0.12)', color: 'rgb(var(--status-muted-fg))' };
}

const QA_DIMS = ['consistency', 'character', 'plot', 'world', 'readability', 'hook', 'ai_flavor', 'word_count_compliance'];

function qaScore(qa: any, key: string) {
  const v = qa?.scores?.[key];
  return v == null ? '—' : v;
}
function qaIssueTitle(qa: any) {
  return (qa?.issues || []).map((it: any) => `${it.severity === 'high' ? '严重' : it.severity === 'medium' ? '中等' : '提示'} · ${issueLabel(it.dimension)}：${it.evidence || it.suggestion || ''}`).join('\n');
}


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

function ConfirmDialog({ open, title, desc, confirmText = '确认', danger, onConfirm, onCancel }: {
  open: boolean; title: string; desc?: string; confirmText?: string; danger?: boolean; onConfirm: () => void; onCancel: () => void;
}) {
  if (!open) return null;
  return (
    <div className="fixed inset-0 z-[80] grid place-items-center p-4" style={{ background: 'rgba(0,0,0,0.55)' }} onMouseDown={onCancel}>
      <div className="bg-ink-100 border border-ink-300 w-full max-w-[420px] p-5 animate-scale-in"
        style={{ borderRadius: 'var(--radius-lg)' }} onMouseDown={e => e.stopPropagation()}>
        <div className="text-[15px] font-semibold text-white">{title}</div>
        {desc && <div className="text-[13px] text-ink-500 mt-2 leading-relaxed">{desc}</div>}
        <div className="flex justify-end gap-2 mt-5">
          <button className="btn-ghost" onClick={onCancel}>取消</button>
          <button className={danger ? 'btn-danger' : 'btn-primary'} onClick={onConfirm}>{confirmText}</button>
        </div>
      </div>
    </div>
  );
}

function rerollWarnStyle(): CSSProperties {
  return {
    background: 'rgba(var(--status-warn-bg),0.08)',
    border: '1px solid rgba(var(--status-warn-bg),0.35)',
    color: 'rgb(var(--status-warn-fg))',
  };
}

/**
 * W414 重新起名确认框（reroll 两段式）：
 * 列出每个槽位「旧名 → 新名」、受影响章/大纲、锁定未动与失败槽位；
 * 只有点「确定重抽」才发 {confirm:true}；取消不发。
 */
function NovelRerollDialog({ view, skipped, busy, error, labelOf, onConfirm, onCancel }: {
  view: NovelRerollView;
  skipped: boolean;
  busy: boolean;
  error: string;
  labelOf: (slot: string) => string;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  const lockedText = novelRerollLockedText(view, labelOf);
  const unsupportedText = novelRerollUnsupportedText(view, labelOf);
  const failedText = novelRerollFailedText(view, labelOf);
  const content = (
    <div className="fixed inset-0 z-[95] flex items-center justify-center p-3"
      style={{ background: 'rgba(0,0,0,0.62)' }}
      role="dialog" aria-modal="true" aria-label="确认重新起名" data-novel-reroll-confirm>
      <div className="glass-panel w-full max-w-lg max-h-[86vh] overflow-y-auto p-4 space-y-3 min-w-0" onClick={e => e.stopPropagation()}>
        <div className="text-[14px] font-semibold text-white">确认重新起名</div>
        <div className="text-[12px] text-ink-600 leading-6">
          将重抽 {view.changes.length} 个未锁定槽位；锁定、count&gt;1 与未能生成的槽位保持原名。
        </div>
        <div className="rounded-lg space-y-1.5 max-h-[34vh] overflow-y-auto pr-0.5" data-reroll-changes>
          {view.changes.map(c => (
            <div key={c.slot} className="rounded-lg px-2.5 py-2 min-w-0"
              style={{ background: 'rgba(var(--ink-200),0.55)', border: '1px solid rgb(var(--ink-300))' }}
              data-reroll-change={c.slot}>
              <div className="flex items-center gap-1.5 flex-wrap min-w-0">
                <span className="text-[12px] text-white font-medium break-words">{c.label || c.slot}</span>
                <span className="chip-soft chip !py-0 text-[10px]">{c.slot}</span>
                {c.role_label && <span className="chip-soft chip !py-0 text-[10px]">{c.role_label}</span>}
                {c.degraded && (
                  <span className="chip !py-0 text-[10px]" style={rerollWarnStyle()}>
                    已降级{c.dropped_filters.length ? `：放弃 ${c.dropped_filters.join('/')}` : ''}
                  </span>
                )}
              </div>
              <div className="flex items-baseline gap-1.5 flex-wrap mt-1 text-[12px] min-w-0">
                <span className="text-ink-500 break-all" data-reroll-old={c.old_name}>{c.old_name || '待命名'}</span>
                <span className="text-ink-500">→</span>
                <span className="text-white font-medium break-all" data-reroll-new={c.new_name}>{c.new_name}</span>
              </div>
            </div>
          ))}
        </div>
        <div className="rounded-lg px-3 py-2 text-[12px] leading-6" style={rerollWarnStyle()} data-reroll-impact>
          {novelRerollImpactMessage(view)}
        </div>
        {view.chapterIdxs.length > 0 && (
          <div className="text-[11px] text-ink-500 leading-5 break-words" data-affected-chapters>
            受影响章节：{view.chapterIdxs.map(i => `第 ${i} 章`).join('、')}
          </div>
        )}
        {view.outlinePaths.length > 0 && (
          <div className="text-[11px] text-ink-500 leading-5 break-words max-h-[120px] overflow-y-auto" data-affected-outline>
            受影响大纲：{view.outlinePaths.slice(0, 20).join('、')}
            {view.outlinePaths.length > 20 ? ` 等 ${view.outlinePaths.length} 条` : ''}
          </div>
        )}
        {lockedText && <div className="text-[11px] text-ink-500 leading-5 break-words" data-reroll-locked>{lockedText}</div>}
        {unsupportedText && <div className="text-[11px] text-ink-500 leading-5 break-words" data-reroll-unsupported>{unsupportedText}</div>}
        {failedText && (
          <div className="rounded-lg px-2.5 py-2 text-[11px] leading-5 break-words" style={rerollWarnStyle()} data-reroll-failed>
            {failedText}
          </div>
        )}
        {skipped && (
          <div className="text-[11px] text-ink-500 leading-5" data-reroll-skipped-hint>
            当前已跳过着名：确认后会恢复使用新名字（取消跳过状态）。
          </div>
        )}
        {error && (
          <div className="text-[11px] break-words" style={{ color: 'rgb(var(--status-error-fg))' }} data-reroll-error>{error}</div>
        )}
        <div className="flex items-center gap-2 justify-end flex-wrap">
          <button type="button" className="btn-ghost !py-1 !px-2.5 text-[11.5px]" disabled={busy}
            data-reroll-cancel onClick={onCancel}>取消</button>
          <button type="button" className="btn-primary !py-1 !px-3 text-[11.5px]" disabled={busy}
            data-reroll-confirm-button onClick={() => { void onConfirm(); }}>{busy ? '提交中…' : '确定重抽'}</button>
        </div>
      </div>
    </div>
  );
  if (typeof document === 'undefined') return null;
  return createPortal(content, document.body);
}

function HelpTip({ title, align = 'left', width = 380, children }: {
  title?: string; align?: 'left' | 'right'; width?: number; children: ReactNode;
}) {
  const [open, setOpen] = useState(false);
  return (
    <span className="relative inline-flex items-center align-middle"
      onMouseEnter={() => setOpen(true)} onMouseLeave={() => setOpen(false)}>
      <button type="button" aria-label={title || '查看说明'} onClick={() => setOpen(v => !v)}
        className="inline-flex items-center justify-center rounded-full border transition-colors hover:opacity-80"
        style={{ width: 18, height: 18, fontSize: 11, fontWeight: 700, lineHeight: 1,
                 borderColor: 'rgb(var(--ink-400))', color: 'rgb(var(--ink-600))', background: 'rgb(var(--ink-200))' }}>
        ?
      </button>
      {open && (
        <div className={`absolute z-[60] top-6 ${align === 'right' ? 'right-0' : 'left-0'} p-3 animate-scale-in`}
          style={{ width, maxWidth: '85vw', background: 'rgb(var(--ink-100))',
                   border: '1px solid rgb(var(--ink-300))', borderRadius: 'var(--radius-md)',
                   boxShadow: '0 20px 50px -20px rgba(0,0,0,0.9)' }}>
          {title && <div className="text-[12px] font-semibold text-white mb-1.5">{title}</div>}
          <div className="text-[11.5px] text-ink-600 leading-relaxed space-y-1">{children}</div>
        </div>
      )}
    </span>
  );
}

function Bar({ percent, indeterminate }: { percent: number; indeterminate?: boolean }) {
  return (
    <div className="progress-track">
      <div className={`progress-fill ${indeterminate ? 'animate-pulse-soft' : ''}`}
        style={{ width: indeterminate ? '38%' : `${Math.max(0, Math.min(100, percent))}%` }} />
    </div>
  );
}

// ---------------- 创作流程定义（含人话说明） ----------------
const STAGE_DEFS = [
  { key: 'concept', label: '① 立意', desc: '生成书名、一句话卖点、题材定位（整本书的起点）' },
  { key: 'names', label: '② 起名', desc: '按灵感槽位生成/选定人名、地名、书名等专名（未解析占位符在此补齐）' },
  { key: 'bible', label: '③ 设定圣经', desc: '生成世界观、力量体系、势力、时间线、术语表' },
  { key: 'characters', label: '④ 角色', desc: '生成主角与重要配角的小传、目标、成长弧线' },
  { key: 'outline', label: '⑤ 分卷大纲', desc: '按目标章数拆分每一章的剧情目标与章末钩子' },
  { key: 'freeze', label: '⑥ 锁定大纲', desc: '确认并冻结大纲，之后的写作严格按它执行' },
] as const;

const STAGE_SHORT: Record<string, string> = {
  concept: '① 立意', names: '② 起名', bible: '③ 设定', characters: '④ 角色', outline: '⑤ 大纲', freeze: '⑥ 锁定',
};

const FLOW: { key: string; label: string }[] = [
  { key: 'concept', label: '立意' }, { key: 'names', label: '起名' }, { key: 'bible', label: '设定圣经' }, { key: 'characters', label: '角色' },
  { key: 'outline', label: '分卷大纲' }, { key: 'freeze', label: '锁定大纲' }, { key: 'writing', label: '写作' },
  { key: 'finalize', label: '定稿' },
];
const STAGE_TO_STEP: Record<string, string> = {
  concept: 'concept', names: 'names', bible: 'bible', characters: 'characters', outline: 'outline',
  freeze: 'freeze', writing: 'writing', write: 'writing', qa: 'writing', finalize: 'finalize',
};
const STAGE_LABEL: Record<string, string> = {
  concept: '立意', names: '起名', bible: '设定圣经', characters: '角色', outline: '分卷大纲', freeze: '锁定大纲',
  writing: '写作', write: '写作', qa: '写作', finalize: '定稿', run_all: '一键成书', chapter_plan: '章纲', build: '已完成', building: '已完成',
};
function stageLabel(s?: string) { return s ? (STAGE_LABEL[s] ?? s) : '—'; }

function listStage(j: any): string {
  const target = Number(j?.target_chapters || 0);
  const count = Number(j?.chapter_count || 0);
  const finals = Number(j?.final_count || 0);
  if (target > 0 && count >= target && finals >= target) return '定稿';
  if (count > 0) return '写作';
  return stageLabel(j?.stage);
}

function listStatus(j: any): { status: string; label: string } {
  if (j?.running) return { status: 'running', label: '创作中' };
  if (Number(j?.queued || 0) > 0) return { status: 'running', label: '排队中' };
  const target = Number(j?.target_chapters || 0);
  const count = Number(j?.chapter_count || 0);
  const finals = Number(j?.final_count || 0);
  const pct = typeof j?.progress?.percent === 'number' ? j.progress.percent : 0;
  if (j?.status === 'published') return { status: 'published', label: '已发布' };
  if (j?.status === 'ready' || j?.status === 'building') return { status: 'ready', label: '已完成' };
  if (j?.status === 'in_review') {
    if (target > 0 && count >= target && finals >= target) return { status: 'ready', label: '已完成' };
    return pct > 0 && pct < 100 ? { status: 'running', label: '创作中' } : { status: 'in_review', label: '自动返修' };
  }
  if (j?.status === 'draft') {
    if (count === 0) return { status: 'draft', label: '未开始' };
    if (target > 0 && count >= target && finals >= target) return { status: 'ready', label: '已完成' };
    if (target > 0 && count >= target) return { status: 'in_review', label: '自动返修' };
    return { status: 'running', label: '创作中' };
  }
  if (j?.status === 'failed') return { status: 'failed', label: '失败' };
  if (j?.status === 'blocked') return { status: 'blocked', label: '已熔断' };
  if (j?.status === 'cancelled') return { status: 'cancelled', label: '已取消' };
  if (j?.status === 'paused') return { status: 'paused', label: '已暂停' };
  return { status: j?.status || 'draft', label: NOVEL_STATUS[j?.status]?.label || '未开始' };
}

function audienceLabel(a?: string) {
  if (a === 'male') return '男频';
  if (a === 'female') return '女频';
  if (a === 'general') return '通用';
  return a || '—';
}
function cleanItem(v: unknown) {
  return String(v ?? '').replace(/^[、，,。；;：:\s]+/, '').replace(/[、，,；;：:\s]+$/, '').trim();
}

function stepState(key: string, st: any, namesView?: NovelNamesStepView): { state: '' | 'active' | 'done'; title?: string; skipped?: boolean } {
  const steps = st?.steps || {};
  const total = st?.target_chapters || 0;
  const job = st?.job || {};
  const activeKey = STAGE_TO_STEP[st?.current_stage] || null;
  // W420：时间线「起名」节点由 GET names 的真实状态驱动（W417 口径），不靠本地猜
  if (key === 'names') {
    if (namesView && namesView.state !== 'pending') {
      if (namesView.state === 'done') return { state: 'done', title: namesView.title };
      if (namesView.state === 'active') return { state: 'active', title: namesView.title };
      // 旧任务无槽位：保持灰色（不显示对勾），但带 title 提示
      return { state: '', title: namesView.title, skipped: true };
    }
    // 后端若未来在 status.steps 提供 names：优先它；旧任务仍按跳过显示
    if (steps.names !== undefined) {
      if (job.has_name_slots === false) return { state: '', title: '旧任务未带槽位，跳过起名', skipped: true };
      if (steps.names) return { state: 'done', title: '起名已完成' };
      return { state: st?.running && activeKey === 'names' ? 'active' : '' };
    }
    // 状态尚未返回：中性（灰），不闪错状态
    return { state: '', title: namesView?.title || '起名状态读取中…' };
  }
  const doneMap: Record<string, boolean> = {
    concept: !!steps.concept,
    bible: !!steps.bible, characters: !!steps.characters,
    outline: !!steps.outline, freeze: !!steps.freeze,
    writing: total > 0 && (steps.qa?.done || 0) >= total,
    finalize: st?.job?.status === 'ready' || st?.job?.status === 'published',
  };
  if (doneMap[key]) return { state: 'done' };
  if (st?.running && activeKey === key) return { state: 'active' };
  if (key === 'writing' && (steps.writing?.done || 0) > 0) return { state: 'active' };
  return { state: '' };
}

function StepTimeline({ st, namesView }: { st: any; namesView?: NovelNamesStepView }) {
  const gapPct = 50 / FLOW.length;
  return (
    <div className="w-full overflow-x-auto pb-1">
      <div className="relative w-full min-w-[680px] pt-1">
        {/* 贯穿全宽的连接线（从第一个圆点到最后一个圆点） */}
        <div className="absolute top-[17px] h-px" style={{ left: `${gapPct}%`, right: `${gapPct}%`, background: 'rgb(var(--ink-300))' }} />
        <div className="relative grid" style={{ gridTemplateColumns: `repeat(${FLOW.length}, minmax(0, 1fr))` }}>
          {FLOW.map((f, i) => {
            const view = stepState(f.key, st, namesView);
            const state = view.state;
            const dataState = state === 'done' ? 'done' : state === 'active' ? 'active' : (view.skipped ? 'skipped' : 'pending');
            return (
              <div key={f.key} className="flex flex-col items-center gap-1.5 px-1"
                title={view.title} data-flow-step={f.key} data-step-state={dataState}>
                <div className={`step-dot ${state} ${state === 'active' ? 'animate-pulse-soft' : ''}`} style={{ background: state === '' ? 'rgb(var(--ink-100))' : undefined }}>
                  {state === 'done' ? (
                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="3" strokeLinecap="round" strokeLinejoin="round"><polyline points="20 6 9 17 4 12" /></svg>
                  ) : String(i + 1)}
                </div>
                <div className={`text-[10.5px] whitespace-nowrap ${state === 'active' ? 'text-white font-medium' : (view.skipped ? 'text-ink-500/70' : 'text-ink-500')}`}>{f.label}</div>
              </div>
            );
          })}
        </div>
      </div>
    </div>
  );
}

function fmtDur(sec?: number | null) {
  if (!sec || sec < 0) return '—';
  const m = Math.floor(sec / 60), s = sec % 60;
  if (m >= 60) return `${Math.floor(m / 60)}h${String(m % 60).padStart(2, '0')}m`;
  return `${m}m${String(s).padStart(2, '0')}s`;
}

function RunPanel({ st, log, namesView }: { st: any; log: { t: string; msg: string }[]; namesView?: NovelNamesStepView }) {
  if (!st) return <div className="glass-panel p-5"><div className="skeleton h-5 w-40 mb-3" /><div className="skeleton h-2 w-full" /></div>;
  const steps = st.steps || {};
  const total = st.target_chapters || 0;
  // 旧任务无起名槽位按「已处理」计入进度（保持旧任务百分比不倒退）；其余按真实状态
  const namesUnit = namesView ? (namesView.state === 'done' || namesView.state === 'skipped' ? 1 : 0) : 0;
  let percent = st.job?.progress?.percent;
  if (typeof percent !== 'number') {
    const doneUnits = ['concept', 'bible', 'characters', 'outline', 'freeze'].filter(k => steps[k]).length
      + (steps.names !== undefined ? (steps.names ? 1 : 0) : namesUnit)
      + Math.max(steps.writing?.done || 0, steps.qa?.done || 0);
    const allUnits = 6 + total;
    percent = allUnits ? Math.round(doneUnits * 100 / allUnits) : 0;
  }
  const running = st.running || st.queued > 0;
  return (
    <div className="glass-panel p-5 sm:p-6">
      <div className="flex items-center justify-between gap-3 flex-wrap mb-3">
        <div className="flex items-center gap-2 min-w-0">
          {st.running ? (
            <span className="inline-flex items-center gap-2 text-[13px] text-white">
              <span className="w-4 h-4 border-2 border-brand-400 border-t-transparent rounded-full animate-spin" />
              正在{stageLabel(st.current_stage)}
              {st.current_chapter ? <span className="text-ink-500">· 第 {st.current_chapter} 章</span> : null}
            </span>
          ) : st.queued > 0 ? (
            <span className="inline-flex items-center gap-2 text-[13px] text-ink-700 animate-pulse-soft">
              <span className="badge-dot" style={{ background: 'rgb(var(--status-info-fg))' }} />排队中（{st.queued}）
            </span>
          ) : (
            <span className="inline-flex items-center gap-2 text-[13px] text-white">
              {st.job?.status === 'ready' || st.job?.status === 'published'
                ? <><svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="rgb(var(--status-success-fg))" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round"><polyline points="20 6 9 17 4 12" /></svg>已完成</>
                : <><NovelStatusBadge status={st.job?.status || 'draft'} /><span className="text-ink-500">{stageLabel(st.current_stage)}</span></>}
            </span>
          )}
        </div>
        <div className="text-[11px] text-ink-500 tabular-nums">
          成本 ¥{st.cost_cny ?? 0} / 预算 ¥{st.budget_cny ?? 0} · 已用时 {fmtDur(st.elapsed_seconds)}
        </div>
      </div>

      <div className="flex items-center gap-3 mb-4">
        <div className="flex-1"><Bar percent={percent} indeterminate={running && percent === 0} /></div>
        <div className="text-[11px] text-ink-600 tabular-nums w-10 text-right">{Math.round(percent)}%</div>
      </div>

      <StepTimeline st={st} namesView={namesView} />

      {!running && (
        <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 mt-4">
          {[
            ['完成章节', `${steps.writing?.done || 0} / ${total || '—'}`],
            ['质检通过', `${st.pass_count || 0} / ${total || '—'}`],
            ['平均质量分', st.avg_score != null ? String(st.avg_score) : '—'],
            ['累计成本', `¥${st.cost_cny ?? 0}`],
          ].map(([k, v]) => (
            <div key={String(k)} className="surface px-3 py-2">
              <div className="text-[10.5px] text-ink-500">{k}</div>
              <div className="text-[15px] text-white tabular-nums mt-0.5">{String(v)}</div>
            </div>
          ))}
        </div>
      )}

      {st.error && (
        <div className="mt-3 rounded-lg px-3.5 py-2.5 text-[12px] flex items-start gap-2"
          style={{ background: 'rgba(var(--status-error-bg),0.08)', border: '1px solid rgba(var(--status-error-bg),0.28)', color: 'rgb(var(--status-error-fg))' }}>
          <span className="mt-1 w-1.5 h-1.5 rounded-full shrink-0" style={{ background: 'rgb(var(--status-error-fg))' }} />{st.error}
        </div>
      )}
      {!running && st.job?.status === 'in_review' && !st.error && (
        <div className="mt-3 rounded-lg px-3.5 py-2.5 text-[12px] flex items-start gap-2"
          style={{ background: 'rgba(var(--status-warn-bg),0.10)', border: '1px solid rgba(var(--status-warn-bg),0.28)', color: 'rgb(var(--status-warn-fg))' }}>
          <span className="mt-1 w-1.5 h-1.5 rounded-full shrink-0" style={{ background: 'rgb(var(--status-warn-fg))' }} />定稿已拦截：存在未通过质检的章节，系统会自动重生成并重新质检。
        </div>
      )}

      {log.length > 0 && (
        <details className="mt-4" open={running}>
          <summary className="text-[11px] text-ink-500 cursor-pointer select-none">过程日志（{log.length}）</summary>
          <div className="mt-2 max-h-32 overflow-y-auto text-[11.5px] space-y-1">
            {[...log].reverse().map((e, i) => (
              <div key={i} className="flex gap-2 text-ink-600">
                <span className="text-ink-500 tabular-nums shrink-0">{e.t}</span><span className="min-w-0 break-words">{e.msg}</span>
              </div>
            ))}
          </div>
        </details>
      )}
    </div>
  );
}

export default function NovelPage({ jobId }: { jobId?: string }) {
  return jobId ? <NovelStudio jobId={jobId} /> : <NovelList />;
}

// ============================ 列表页 ============================
function NovelList() {
  const { push, view } = useToasts();
  const [items, setItems] = useState<any[]>([]);
  const [loading, setLoading] = useState(true);
  const [open, setOpen] = useState(false);
  const load = useCallback(async () => {
    try {
      const d = await api.novelList();
      setItems(d.items || []);
    } catch (e) { push('error', '加载失败', errMsg(e)); }
    finally { setLoading(false); }
  }, [push]);
  useEffect(() => { load(); const id = setInterval(load, 8000); return () => clearInterval(id); }, [load]);

  return (
    <div className="space-y-5">
      {view}
      <div className="flex items-end justify-between gap-4 flex-wrap animate-fade-in">
        <div className="min-w-0">
          <h1 className="headline-lg text-[22px] sm:text-[24px]">AI 小说创作</h1>
          <p className="text-sm text-ink-500 mt-1">主题 → 分阶段创作 → 质检返修 → 成书 / 有声书。每一步都有进度与结果。</p>
        </div>
        <div className="flex items-center gap-2 shrink-0">
          <button className="btn-primary" onClick={() => setOpen(true)}>＋ 新建创作</button>
        </div>
      </div>

      <CreateNovelDialog
        open={open}
        onClose={() => setOpen(false)}
        onCreated={(job) => {
          setOpen(false);
          push('success', '创作任务已创建', '已进入工作台，可点击「一键成书」自动生成');
          goto(`#/novel/${job.job_id}`);
        }}
      />

      <div className="glass-panel !p-0 overflow-hidden">
        {loading ? (
          <div className="p-6 space-y-3">{[1, 2, 3].map(i => <div key={i} className="skeleton h-10 w-full" />)}</div>
        ) : items.length === 0 ? (
          <div className="py-16 text-center">
            <div className="text-[13px] text-ink-500">还没有创作任务</div>
            <button className="btn-ghost mt-3" onClick={() => setOpen(true)}>＋ 新建第一本</button>
          </div>
        ) : (
          <table className="w-full text-[13px]">
            <thead>
              <tr className="text-left text-ink-500 border-b border-ink-300/70">
                <th className="px-4 py-2.5 font-medium">标题</th>
                <th className="px-4 py-2.5 font-medium">题材</th>
                <th className="px-4 py-2.5 font-medium">阶段</th>
                <th className="px-4 py-2.5 font-medium">状态</th>
                <th className="px-4 py-2.5 font-medium hidden sm:table-cell">进度</th>
                <th className="px-4 py-2.5 font-medium hidden md:table-cell">章节</th>
                <th className="px-4 py-2.5 font-medium hidden lg:table-cell">总字数</th>
              </tr>
            </thead>
            <tbody>
              {items.map(j => {
                const rawPct = typeof (j.progress || {}).percent === 'number' ? j.progress.percent : null;
                const chapterPct = Number(j.target_chapters || 0) > 0
                  ? (Number(j.chapter_count || 0) * 100 / Number(j.target_chapters)) : null;
                const pct = rawPct == null && chapterPct == null ? null : Math.max(rawPct || 0, chapterPct || 0);
                const statusView = listStatus(j);
                return (
                  <tr key={j.job_id} onClick={() => goto(`#/novel/${j.job_id}`)}
                    className="border-b border-ink-300/40 hover:bg-ink-200/40 transition-colors cursor-pointer">
                    <td className="px-4 py-3 text-white truncate max-w-[240px]" data-novel-list-title>
                      {dramaTextHasToken(j.title)
                        ? <NovelJobNameText jobId={j.job_id} text={j.title} />
                        : (j.title || '(未命名)')}
                    </td>
                    <td className="px-4 py-3 text-ink-600">{j.genre || '—'}{j.subgenre ? ` · ${j.subgenre}` : ''}</td>
                    <td className="px-4 py-3 text-ink-600">{listStage(j)}</td>
                    <td className="px-4 py-3"><NovelStatusBadge status={statusView.status} label={statusView.label} /></td>
                    <td className="px-4 py-3 hidden sm:table-cell">
                      <div className="flex items-center gap-2 w-[120px]">
                        <div className="flex-1"><Bar percent={pct ?? 0} /></div>
                        <span className="text-[11px] text-ink-500 tabular-nums w-8">{pct != null ? `${Math.round(pct)}%` : '—'}</span>
                      </div>
                    </td>
                    <td className="px-4 py-3 text-ink-600 tabular-nums hidden md:table-cell">{j.chapter_count ?? 0}{j.target_chapters ? ` / ${j.target_chapters}` : ''} 章</td>
                    <td className="px-4 py-3 text-ink-600 tabular-nums hidden lg:table-cell">{Number(j.total_words || 0).toLocaleString()} 字</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
}

// ============================ 工作台 ============================
const TABS = [
  { key: 'concept', label: '立意' }, { key: 'names', label: '起名' }, { key: 'bible', label: '设定圣经' }, { key: 'characters', label: '角色' },
  { key: 'outline', label: '大纲' }, { key: 'chapters', label: '章节' },
] as const;
type TabKey = typeof TABS[number]['key'];

function stageGate(stage: string, st: any): { ok: boolean; why?: string } {
  const steps = st?.steps || {};
  if (['ready', 'published'].includes(st?.job?.status)) {
    return { ok: false, why: '已定稿：不能再执行前置创作流程。如需重做，请新建或删除任务。' };
  }
  if (stage === 'concept') return { ok: true };
  if (stage === 'names') return steps.concept ? { ok: true } : { ok: false, why: '请先完成「① 立意」' };
  if (stage === 'bible') return steps.concept ? { ok: true } : { ok: false, why: '请先完成「① 立意」' };
  if (stage === 'characters') return steps.bible ? { ok: true } : { ok: false, why: '请先完成「③ 设定圣经」' };
  if (stage === 'outline') return steps.characters ? { ok: true } : { ok: false, why: '请先完成「④ 角色」' };
  if (stage === 'freeze') return steps.outline ? { ok: true } : { ok: false, why: '请先生成「⑤ 分卷大纲」' };
  if (stage === 'write') {
    if (!steps.freeze) return { ok: false, why: '请先「⑥ 锁定大纲」' };
    if ((st?.target_chapters || 0) > 0 && (steps.writing?.done || 0) >= st.target_chapters) {
      return { ok: false, why: '全部章节已生成；如需重写请到「章节」里单章重生成' };
    }
    return { ok: true };
  }
  if (stage === 'qa' || stage === 'finalize') return (steps.writing?.done || 0) > 0 ? { ok: true } : { ok: false, why: '请先生成章节' };
  return { ok: true };
}

function NovelStudio({ jobId }: { jobId: string }) {
  const { push, view } = useToasts();
  const [st, setSt] = useState<any>(null);
  // W408：小说任务 names 状态（展示占位符 / 起名阶段共用缓存；旧任务 has_name_slots=false 不发展示请求）
  const namesState = useNovelNames(jobId, {
    candidates: 0,
    enabled: st ? st.job?.has_name_slots !== false : false,
  });
  const [payload, setPayload] = useState<any>(null);
  const [tab, setTab] = useState<TabKey>('chapters');
  const [busy, setBusy] = useState(false);
  const [log, setLog] = useState<{ t: string; msg: string }[]>([]);
  const prevRef = useRef<any>(null);
  const [dlg, setDlg] = useState<{ open: boolean; title: string; desc?: string; danger?: boolean; confirmText?: string; onConfirm: () => void }>({ open: false, title: '', onConfirm: () => {} });
  // W414 重新起名（reroll）两段式：预览结果 → 确认框 → 确认请求
  const [reroll, setReroll] = useState<NovelRerollView | null>(null);
  const [rerollSkipped, setRerollSkipped] = useState(false);
  const [rerollBusy, setRerollBusy] = useState(false);
  const [rerollError, setRerollError] = useState('');

  const [bible, setBible] = useState(''); const [chars, setChars] = useState(''); const [outline, setOutline] = useState('');
  const dirty = useRef({ bible: false, chars: false, outline: false });
  const [idx, setIdx] = useState<number | null>(null);
  const [content, setContent] = useState(''); const [loadedContent, setLoadedContent] = useState('');
  const [version, setVersion] = useState<number | null>(null);
  const [chapterQa, setChapterQa] = useState<any>(null);
  const [versions, setVersions] = useState<any[]>([]);

  const pushLog = useCallback((msg: string) => {
    const t = new Date().toLocaleTimeString('zh-CN', { hour12: false });
    setLog(l => [...l.slice(-19), { t, msg }]);
  }, []);

  const loadDetail = useCallback(async () => {
    try {
      const d = await api.novelStatus(jobId);
      setSt(d);
      const prev = prevRef.current;
      if (prev) {
        if (!prev.running && d.running) pushLog(`开始处理：${stageLabel(d.current_stage)}`);
        if (prev.current_stage !== d.current_stage && d.running) pushLog(`进入阶段：${stageLabel(d.current_stage)}`);
        if ((prev.steps?.writing?.done || 0) !== (d.steps?.writing?.done || 0)) pushLog(`已完成 ${d.steps?.writing?.done || 0} 章`);
        if (prev.job?.status !== d.job?.status) pushLog(`任务状态：${d.job?.status}`);
      }
      prevRef.current = d;
    } catch (e) { /* 静默 */ }
  }, [jobId, pushLog]);

  useEffect(() => { loadDetail(); const id = setInterval(loadDetail, 3000); return () => clearInterval(id); }, [loadDetail]);

  const loadPayload = useCallback(async () => {
    try {
      const p = await api.novelPayload(jobId);
      setPayload(p);
      if (!dirty.current.bible) setBible(p.bible ? JSON.stringify(p.bible, null, 2) : '');
      if (!dirty.current.chars) setChars(p.characters ? JSON.stringify(p.characters, null, 2) : '');
      if (!dirty.current.outline) setOutline(p.outline?.chapters ? JSON.stringify(p.outline.chapters, null, 2) : '');
    } catch (e) { /* ignore */ }
  }, [jobId]);

  const stepsSig = st ? JSON.stringify(st.steps) : '';
  useEffect(() => { loadPayload(); }, [stepsSig, loadPayload]);
  // W408：起名阶段/改名后 job.title、names_version、names_skipped 变化时重新读取 payload
  const namesJobSig = `${st?.job?.title || ''}|${st?.job?.names_version ?? 0}|${st?.job?.names_skipped ? 1 : 0}`;
  useEffect(() => {
    if (!st) return;
    const t = setTimeout(() => { void loadPayload(); }, 500);
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [namesJobSig, loadPayload]);

  const loadChapter = useCallback(async (i: number) => {
    try {
      const d = await api.novelChapter(jobId, i);
      setContent(d.content || ''); setLoadedContent(d.content || '');
      setVersion(d.version); setChapterQa(d.qa);
      const vv = await api.novelChapterVersions(jobId, i);
      setVersions(vv.versions || []);
    } catch (e) { push('error', '读取章节失败', errMsg(e)); }
  }, [jobId, push]);

  const selChapter = st?.chapters?.find((c: any) => c.chapter_idx === idx);
  useEffect(() => {
    if (idx != null) loadChapter(idx);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [idx, selChapter?.version]);

  const editTitle = async () => {
    if (idx == null) return;
    const cur = selChapter?.title || '';
    const t = window.prompt('修改本章标题（2–10 字，不要带「第X章」）', cur);
    if (t == null) return;
    const val = t.trim();
    if (!val) { push('info', '标题不能为空'); return; }
    try {
      await api.novelPatchTitle(jobId, idx, val, version ?? undefined);
      push('success', '章节标题已更新');
      await loadChapter(idx); await loadDetail();
    } catch (e) { push('error', '修改标题失败', errMsg(e)); }
  };

  const doAct = async (stage: string, body?: Record<string, any>, label?: string) => {
    setBusy(true);
    const lb = label || stageLabel(stage);
    pushLog(`已提交：${lb}`);
    push('info', `已提交：${lb}`, '任务已进入队列，下方可查看实时进度');
    try {
      const r = await api.novelStage(jobId, stage, body);
      push('success', `${lb} 已入队`, `排队 ${r.queued} 个步骤`);
      setTimeout(loadDetail, 700);
    } catch (e) { push('error', '提交失败', errMsg(e)); }
    finally { setBusy(false); }
  };
  const runAll = async () => {
    setBusy(true); const resume = job.status === 'failed' || job.status === 'needs_human';
    const label = resume ? '继续成书' : '一键成书';
    pushLog(`已提交：${label}`); push('info', `${label}已启动`, resume ? '将从已有进度继续，不会重写已完成阶段和章节' : '将自动完成全流程，实时进度见下方');
    try { await api.novelRunAll(jobId); setTimeout(loadDetail, 700); }
    catch (e) { push('error', '启动失败', errMsg(e)); } finally { setBusy(false); }
  };
  const toAudio = async () => {
    setBusy(true);
    try { const r = await api.novelToAudiobook(jobId, false); push('success', '已转有声书项目', `项目 ${String(r.project_id).slice(0, 8)}…（${r.status}）`); loadDetail(); }
    catch (e) { push('error', '转有声书失败', errMsg(e)); } finally { setBusy(false); }
  };
  const saveText = async (kind: 'bible' | 'characters' | 'outline') => {
    try {
      if (kind === 'bible') { await api.novelPatchBible(jobId, JSON.parse(bible || '{}')); dirty.current.bible = false; }
      else if (kind === 'characters') { await api.novelPatchCharacters(jobId, JSON.parse(chars || '[]')); dirty.current.chars = false; }
      else { await api.novelPatchOutline(jobId, JSON.parse(outline || '[]')); dirty.current.outline = false; }
      push('success', '已保存'); await loadPayload();
    } catch (e) { push('error', '保存失败（请检查 JSON 格式）', errMsg(e)); }
  };
  const saveChapter = async () => {
    if (idx == null) return;
    try {
      const r = await api.novelPatchChapter(jobId, idx, content, version ?? undefined);
      setVersion(r.version); setLoadedContent(content);
      push('success', `已保存为 v${r.version}`);
      await loadChapter(idx); await loadDetail();
    } catch (e) { push('error', '保存失败', errMsg(e)); }
  };
  const del = () => setDlg({
    open: true, title: '删除该创作任务？', desc: '将删除全部章节、设定、质检与文件，且不可恢复。', danger: true,
    confirmText: '删除',
    onConfirm: async () => {
      setDlg(d => ({ ...d, open: false }));
      try { await api.novelDelete(jobId); push('success', '已删除'); goto('#/novel'); }
      catch (e) { push('error', '删除失败', errMsg(e)); }
    },
  });
  const doPause = async () => { try { await api.novelPause(jobId); push('success', '已暂停', '本书后续任务将不再推进，可随时恢复'); loadDetail(); } catch (e) { push('error', '暂停失败', errMsg(e)); } };
  const doResume = async () => { try { await api.novelResume(jobId); push('success', '已恢复', '将从已完成章节之后继续'); loadDetail(); } catch (e) { push('error', '恢复失败', errMsg(e)); } };
  const doCancel = async () => { try { await api.novelCancel(jobId); push('success', '已取消', '本书所有排队任务已终止'); loadDetail(); } catch (e) { push('error', '取消失败', errMsg(e)); } };
  const exportFmt = async (fmt: string) => {
    try { await downloadAuthed(`/api/novel/jobs/${jobId}/export?format=${fmt}`, `book.${fmt}`); push('success', `已导出 ${fmt}`); }
    catch (e) { push('error', '导出失败', errMsg(e)); }
  };
  const exportPkg = async () => {
    try { await downloadAuthed(`/api/novel/jobs/${jobId}/publish-package`, 'publish_package.zip'); push('success', '已导出上架包'); }
    catch (e) { push('error', '导出失败', errMsg(e)); }
  };
  const loadVersion = async (v: number) => {
    if (idx == null) return;
    try { const d = await api.novelVersion(jobId, idx, v); setContent(d.content || ''); push('info', `已载入 v${v} 到编辑器`, '确认后可「保存修订」生成新版本'); }
    catch (e) { push('error', '读取版本失败', errMsg(e)); }
  };
  const closeChapter = () => {
    if (content !== loadedContent && !window.confirm('当前修改未保存，关闭将丢失，继续？')) return;
    setIdx(null); setContent(''); setLoadedContent(''); setVersion(null); setChapterQa(null); setVersions([]);
  };
  const recheckChapter = async (chapterIdx: number) => {
    await doAct('qa', { chapter_idx: chapterIdx }, `重新质检第${chapterIdx}章`);
    setTimeout(() => loadChapter(chapterIdx), 900);
  };
  const regenChapter = async (chapterIdx: number) => {
    await doAct('write', { chapter_idx: chapterIdx }, `重生成第${chapterIdx}章`);
    setTimeout(() => loadChapter(chapterIdx), 900);
  };

  const namesData = namesState.data;
  const namesSkipped = !!(namesData?.skipped || namesData?.names_skipped);
  // W420：顶部时间线「② 起名」节点状态（GET names 驱动；加载中保持中性，不闪错）
  const namesView = novelNamesStepView(namesData, {
    hasSlots: st ? st.job?.has_name_slots !== false : null,
    loading: namesState.loading,
    error: !!namesState.error,
  });

  if (!st) {
    return <div className="space-y-5"><div className="glass-panel p-6"><div className="skeleton h-6 w-48 mb-3" /><div className="skeleton h-2 w-full" /></div></div>;
  }
  const job = st.job || {};
  const ready = job.status === 'ready' || job.status === 'published';
  const studioStatus = st.running
    ? { status: 'running', label: '生成中' }
    : listStatus({ ...job, chapter_count: st.chapters?.length || 0,
        target_chapters: st.target_chapters, final_count: st.final_count, progress: job.progress, running: st.running });
  const dirtyChapter = content !== loadedContent;
  const namedCount = (namesState.data?.slots || []).filter((s: any) => String(s.name ?? '').trim()).length;
  const namesRunLabel = novelStageButtonLabel(namesState.data);
  const namesAction = novelNamesAction(namesState.data);
  const rerollSlotLabel = (slot: string) => {
    const s = (namesState.data?.slots || []).find(x => x.slot === slot);
    return s?.label || slot;
  };
  const namesRefreshKey = [
    st.current_stage || '', st.running ? 'r' : '', st.queued || 0,
    job.names_version ?? 0, job.names_skipped ? 1 : 0, job.has_name_slots === false ? 0 : 1,
    st.steps?.concept ? 1 : 0, st.steps?.bible ? 1 : 0, st.steps?.characters ? 1 : 0,
    st.steps?.outline ? 1 : 0, namesState.data?.names_version ?? 0,
  ].join('|');
  /** 预览重抽：只发 {confirm:false}，有 changes 才弹确认框；无变化/关闭给提示 */
  const startReroll = async () => {
    if (rerollBusy) return;
    setRerollBusy(true);
    setRerollError('');
    try {
      const resp = await api.novelNameReroll(jobId, false);
      const view = normalizeNovelReroll(resp);
      const reason = novelRerollNoChangeReason(view);
      if (reason) {
        const extra = [novelRerollLockedText(view, rerollSlotLabel), novelRerollUnsupportedText(view, rerollSlotLabel)]
          .filter(Boolean).join('；');
        push('info', reason === NOVEL_REROLL_NO_CHANGE_TEXT ? '没有可重抽的槽位' : '无法重抽',
          extra ? `${reason}；${extra}` : reason);
        return;
      }
      setRerollSkipped(namesSkipped);
      setReroll(view);
    } catch (e) {
      const msg = novelNameErrorText(e);
      push('error', '重抽预览失败', msg);
      void namesState.refresh({ candidates: 5 });
      void loadDetail();
    } finally {
      setRerollBusy(false);
    }
  };

  /** 确认重抽：发 {confirm:true} 按同一 seed 复算并落库；按确认结果刷新 names/台账/占位符与页面 */
  const confirmReroll = async () => {
    if (!reroll || rerollBusy) return;
    setRerollBusy(true);
    setRerollError('');
    const preview = reroll;
    try {
      const resp = await api.novelNameReroll(jobId, true);
      if (!novelRerollConfirmedOk(resp)) {
        setRerollError('后端未确认重抽生效，请稍后重试');
        return;
      }
      const view = normalizeNovelReroll(resp);
      const reason = novelRerollNoChangeReason(view);
      if (reason) {
        setReroll(null);
        push('info', reason === NOVEL_REROLL_NO_CHANGE_TEXT ? '没有可重抽的槽位' : '无法重抽', reason);
      } else {
        const differed = novelRerollChangesDiffer(preview.changes, view.changes);
        setReroll(null);
        push('success', '重新起名已生效', novelRerollNotice(view, differed));
      }
      await namesState.refresh({ candidates: 5 });
      void loadDetail();
      void loadPayload();
    } catch (e) {
      const msg = novelNameErrorText(e);
      setRerollError(msg);
      push('error', '重新起名失败', msg);
      void namesState.refresh({ candidates: 5 });
      void loadDetail();
    } finally {
      setRerollBusy(false);
    }
  };

  /**
   * 起名阶段按钮（阶段条与起名面板共用）：
   * - 没生成过 / 仍有未命名槽位 → 补齐推荐名（POST /stage/names，只补缺失）；
   * - 全部已定名（或已跳过着名）→ reroll 两段式（POST /names/reroll，先预览再确认）。
   */
  const runNamesStage = () => {
    if (!namesState.data) {
      push('info', '起名状态尚未加载', '请稍后重试');
      return;
    }
    if (!namesState.data.has_slots) {
      push('info', '该任务未带起名槽位', '沿用原有流程');
      return;
    }
    if (!namesState.data.naming_enabled) {
      push('info', '起名生成已关闭', '无法补齐或重抽推荐名');
      return;
    }
    if (namesAction === 'none') {
      push('info', '没有可操作的槽位', '请先刷新起名状态');
      return;
    }
    const label = namesRunLabel;
    if (namesAction === 'reroll') {
      void startReroll();
      return;
    }
    if (namesSkipped) {
      push('info', '已跳过着名', '先取消跳过，再补齐推荐名');
      return;
    }
    setDlg({
      open: true,
      title: `${label}？`,
      desc: namedCount > 0
        ? '会运行起名阶段补齐缺失槽位的推荐名，并影响后续设定/大纲/正文；已写正文不会自动替换。已锁定或手选的槽位不会覆盖。'
        : '会运行起名阶段为未选槽位生成推荐名，并影响后续设定/大纲/正文；已写正文不会自动替换。',
      confirmText: label,
      onConfirm: async () => {
        setDlg(d => ({ ...d, open: false }));
        await doAct('names', undefined, label);
        setTimeout(() => { void namesState.refresh(); }, 900);
      },
    });
  };

  return (
    <div className="space-y-5">
      {view}
      <ConfirmDialog open={dlg.open} title={dlg.title} desc={dlg.desc} danger={dlg.danger}
        confirmText={dlg.confirmText || '确认'} onConfirm={dlg.onConfirm} onCancel={() => setDlg(d => ({ ...d, open: false }))} />
      {reroll && (
        <NovelRerollDialog
          view={reroll}
          skipped={rerollSkipped}
          busy={rerollBusy}
          error={rerollError}
          labelOf={rerollSlotLabel}
          onConfirm={() => { void confirmReroll(); }}
          onCancel={() => { if (!rerollBusy) { setReroll(null); setRerollError(''); } }}
        />
      )}

      <div className="glass-panel p-5 sm:p-6">
        <div className="flex items-start justify-between gap-4 flex-wrap">
          <div className="min-w-0">
            <a href="#/novel" className="btn-ghost !py-1.5 !px-3 text-[12.5px] inline-flex items-center gap-2 mb-2" title="返回作品列表">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M19 12H5" /><path d="m12 19-7-7 7-7" /></svg>
              返回作品列表
            </a>
            <div className="flex items-center gap-2 mt-1.5 flex-wrap">
              <h1 className="headline text-xl sm:text-2xl truncate" data-novel-job-title>
                {dramaTextHasToken(job.title)
                  ? <NovelJobNameText jobId={jobId} text={job.title} />
                  : (job.title || '(未命名作品)')}
              </h1>
              <NovelStatusBadge status={studioStatus.status} label={studioStatus.label} />
              <span className="chip-soft">{job.genre || ''}{job.subgenre ? ` · ${job.subgenre}` : ''}</span>
              <span className="chip-soft">阶段 · {stageLabel(st.current_stage)}</span>
            </div>
            <div className="text-[11.5px] text-ink-500 mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1">
              <span>目标 {st.target_chapters} 章</span>
              <span>成本 ¥{st.cost_cny} / 预算 ¥{st.budget_cny}</span>
              <span>更新 {relativeTime(job.updated_at)}</span>
            </div>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            <button className="btn-primary" disabled={busy || ready || st.running || (st.queued || 0) > 0} onClick={runAll}
              title={ready ? '已定稿：如需重做请新建或删除任务' : (st.running || (st.queued || 0) > 0 ? '任务正在生成中' : ((job.status === 'failed' || job.status === 'needs_human') ? '从已有进度继续，不重写已完成阶段和章节' : ''))}>
              {(st.running || (st.queued || 0) > 0) ? '生成中…' : ((job.status === 'failed' || job.status === 'needs_human') ? '继续成书' : '一键成书')}
            </button>
            <button className="btn-ghost" disabled={!ready || busy} onClick={toAudio} title={!ready ? '定稿后可转有声书' : ''}>转有声书</button>
          </div>
        </div>
      </div>

      <RunPanel st={st} log={log} namesView={namesView} />

      <div className="grid grid-cols-1 lg:grid-cols-[1fr_auto] gap-4">
        <div className="glass-panel p-4 min-w-0">
          <div className="flex items-center gap-2 mb-2.5">
            <div className="eyebrow">创作流程（按 ①→⑥ 顺序，或直接「一键成书」）</div>
            <HelpTip title="创作流程说明" width={430}>
              <div className="space-y-1">
                {STAGE_DEFS.map(s => <div key={s.key}><b className="text-ink-800">{s.label}</b>：{s.desc}</div>)}
                <div><b className="text-ink-800">生成全部章节</b>：按锁定后的大纲补齐第 1…N 章正文（只写作，不含质检；已定稿章节自动跳过）。</div>
                <div><b className="text-ink-800">生成定稿</b>：汇总每章最新稿生成 final.md；只有全部章节存在且质检通过才置「已就绪」，未通过章节会自动返修。</div>
                <div className="text-ink-500">已定稿后 ①–⑥ 会自动锁定。</div>
              </div>
            </HelpTip>
          </div>
          <div className="flex flex-nowrap items-center gap-1.5 overflow-x-auto pb-0.5">
            {STAGE_DEFS.map(s => {
              const g = stageGate(s.key, st);
              const noSlots = s.key === 'names' && st.job?.has_name_slots === false;
              return (
                <button key={s.key} className="btn-ghost !py-1 !px-2 text-[11.5px] whitespace-nowrap shrink-0"
                  data-stage-button={s.key}
                  disabled={busy || !g.ok || noSlots}
                  title={noSlots ? '旧任务未带起名槽位，沿用原有流程'
                    : s.key === 'names' ? `${s.desc}；当前按钮：${namesRunLabel}`
                      : (g.ok ? s.desc : g.why)}
                  onClick={() => { if (s.key === 'names') runNamesStage(); else doAct(s.key); }}>
                  {STAGE_SHORT[s.key] || s.label}
                </button>
              );
            })}
            {(() => { const g = stageGate('write', st); return (
              <button className="btn-ghost !py-1 !px-2 text-[11.5px] whitespace-nowrap shrink-0" disabled={busy || !g.ok}
                title={g.ok ? '补齐未完成章节：按大纲生成第 1…N 章正文，已定稿章节自动跳过（不含质检）' : g.why} onClick={() => doAct('write', undefined, '生成全部章节')}>生成章节</button>
            ); })()}
            {(() => { const g = stageGate('finalize', st); return (
              <button className="btn-ghost !py-1 !px-2 text-[11.5px] whitespace-nowrap shrink-0" disabled={busy || !g.ok}
                title={g.ok ? '汇总最新章节生成定稿文件；未通过质检的章节会自动返修并重新质检' : g.why} onClick={() => doAct('finalize', undefined, '生成定稿')}>定稿</button>
            ); })()}
          </div>
        </div>
        <div className="glass-panel p-4 min-w-0">
          <div className="flex items-center gap-2 mb-2.5">
            <div className="eyebrow">交付与运维</div>
            <HelpTip title="交付与运维说明" align="right" width={360}>
              <div><b className="text-ink-800">暂停</b>：当前正在进行的单次生成完成后，不再推进后续阶段/章节，可恢复。</div>
              <div><b className="text-ink-800">恢复</b>：从已完成章节之后继续。</div>
              <div><b className="text-ink-800">取消</b>：终止本书所有排队任务。</div>
              <div className="text-ink-500">以上操作均作用于本书的全部任务。</div>
              <div><b className="text-ink-800">导出</b>：md / txt / epub / docx；上架包为 zip 素材包（书籍信息、md、分章、AI 标识说明）。</div>
            </HelpTip>
          </div>
          <div className="flex flex-wrap gap-2">
            {(['md', 'txt', 'epub', 'docx'] as const).map(f => (
              <button key={f} className="btn-ghost !py-1.5 !px-2.5 text-[12px]" onClick={() => exportFmt(f)}>{f}</button>
            ))}
            <button className="btn-ghost !py-1.5 !px-2.5 text-[12px]" onClick={exportPkg}>上架包</button>
            <span className="w-px self-stretch" style={{ background: 'rgb(var(--ink-300))' }} />
            <button className="btn-ghost !py-1.5 !px-2.5 text-[12px]" title="暂停本书全部任务，可恢复" onClick={doPause}>暂停</button>
            <button className="btn-ghost !py-1.5 !px-2.5 text-[12px]" title="从已完成进度继续本书" onClick={doResume}>恢复</button>
            <button className="btn-ghost !py-1.5 !px-2.5 text-[12px]" title="终止本书全部排队任务" onClick={doCancel}>取消</button>
            <button className="btn-outline !py-1.5 !px-2.5 text-[12px]" style={{ color: 'rgb(var(--status-error-fg))', borderColor: 'rgba(var(--status-error-bg),0.4)' }} onClick={del}>删除</button>
          </div>

        </div>
      </div>

      <div className="glass-panel !p-1.5 overflow-x-auto">
        <div className="flex items-center gap-1 py-0.5">
          {TABS.map(t => (
            <button key={t.key} onClick={() => setTab(t.key)}
              className={`tab-indicator whitespace-nowrap shrink-0 ${tab === t.key ? 'text-white' : 'text-ink-500 hover:text-ink-800'}`}
              style={tab === t.key ? { background: 'rgb(var(--brand-600))' } : undefined}>{t.label}</button>
          ))}
        </div>
      </div>

      {tab === 'concept' && (
        <div className="glass-panel p-5" data-novel-concept>
          {payload?.concept ? (
            <div className="space-y-3 text-[13.5px] text-ink-700">
              <div><span className="text-ink-500 text-[11px] block mb-0.5">书名</span><span className="text-white font-medium text-[15px]"><NovelNameText text={payload.concept.title} names={namesData} useLedgerNames={!namesSkipped} /></span></div>
              <div><span className="text-ink-500 text-[11px] block mb-0.5">一句话</span><NovelNameText text={payload.concept.premise} names={namesData} useLedgerNames={!namesSkipped} /></div>
              <div className="flex flex-wrap gap-x-8 gap-y-2">
                <div><span className="text-ink-500 text-[11px] block mb-0.5">题材 / 受众</span>
                  {payload.concept.genre}{payload.concept.subgenre ? ` · ${payload.concept.subgenre}` : ''} / {audienceLabel(payload.concept.audience)}
                </div>
                <div className="min-w-0">
                  <span className="text-ink-500 text-[11px] block mb-0.5">卖点</span>
                  <ul className="space-y-1">
                    {(Array.isArray(payload.concept.selling_points) ? payload.concept.selling_points : []).map((sp: any, i: number) => (
                      <li key={i} className="flex gap-2"><span style={{ color: 'rgb(var(--brand-300))' }}>·</span><span><NovelNameText text={cleanItem(sp)} names={namesData} useLedgerNames={!namesSkipped} /></span></li>
                    ))}
                  </ul>
                </div>
              </div>
            </div>
          ) : <Empty text="尚未生成立意，点击上方「① 立意」。" />}
        </div>
      )}
      {tab === 'names' && (
        <NovelNamesTab
          jobId={jobId}
          push={push}
          refreshKey={namesRefreshKey}
          onChanged={() => { void loadDetail(); void loadPayload(); void namesState.refresh(); }}
          onRunStage={runNamesStage}
          stageBusy={busy || st.running || (st.queued || 0) > 0}
          stageRunning={!!st.running}
          currentStage={st.current_stage}
        />
      )}
      {tab === 'bible' && <PanelEditor hint="设定圣经 JSON：world / power_system / timeline / factions / glossary" value={bible} onChange={v => { setBible(v); dirty.current.bible = true; }} onSave={() => saveText('bible')} dirty={dirty.current.bible} names={namesData} useLedgerNames={!namesSkipped} />}
      {tab === 'characters' && <PanelEditor hint="角色数组 JSON：name / role / personality / goal / arc / knowledge_boundary" value={chars} onChange={v => { setChars(v); dirty.current.chars = true; }} onSave={() => saveText('characters')} dirty={dirty.current.chars} names={namesData} useLedgerNames={!namesSkipped} />}
      {tab === 'outline' && <PanelEditor hint="分卷章纲数组 JSON：idx / title / goal / conflict / key_events / hooks / word_target" value={outline} onChange={v => { setOutline(v); dirty.current.outline = true; }} onSave={() => saveText('outline')} dirty={dirty.current.outline} names={namesData} useLedgerNames={!namesSkipped} />}

      {tab === 'chapters' && (
        <div className="space-y-3">
          <div className="glass-panel !p-0 overflow-hidden">
            <div className="px-4 py-3 border-b border-ink-300/70 flex items-center justify-between flex-wrap gap-2">
              <div className="flex items-center gap-2">
                <div className="text-[13px] text-white font-medium">章节与质检</div>
                <span className="chip-soft">点击章节行查看内容</span>
              </div>
              <div className="text-[11px] text-ink-500">
                共 {st.chapters?.length || 0} 章 · 通过 {st.pass_count || 0} 章 · 平均分 {st.avg_score ?? '—'}
              </div>
            </div>
            {(!st.chapters || st.chapters.length === 0) ? <Empty text="尚无章节，先生成章节或一键成书。" /> : (
              <div className="overflow-x-auto">
                <table className="w-full min-w-[1320px] text-[12px]">
                  <thead>
                    <tr className="text-left text-ink-500 border-b border-ink-300/60">
                      <th className="px-3 py-2 font-medium min-w-[180px]">章节</th>
                      <th className="px-2 py-2 font-medium">字数</th>
                      <th className="px-2 py-2 font-medium">状态</th>
                      <th className="px-2 py-2 font-medium">综合分</th>
                      <th className="px-2 py-2 font-medium">判定</th>
                      {QA_DIMS.map(k => <th key={k} className="px-2 py-2 font-medium whitespace-nowrap">{dimLabel(k)}</th>)}
                      <th className="px-2 py-2 font-medium">问题</th>
                    </tr>
                  </thead>
                  <tbody>
                    {st.chapters.map((c: any) => {
                      const vm = verdictMeta(c.qa?.verdict ?? c.verdict);
                      const issueCount = c.qa?.issues?.length ?? c.issue_count ?? 0;
                      return (
                        <tr key={c.chapter_idx} onClick={() => setIdx(c.chapter_idx)} tabIndex={0}
                          onKeyDown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); setIdx(c.chapter_idx); } }}
                          className="border-b border-ink-300/40 hover:bg-ink-200/40 focus:bg-ink-200/40 outline-none transition-colors cursor-pointer">
                          <td className="px-3 py-2.5 text-white whitespace-nowrap">第{c.chapter_idx}章 <NovelNameText text={c.title || ''} names={namesData} useLedgerNames={!namesSkipped} /></td>
                          <td className="px-2 py-2.5 text-ink-600 tabular-nums">{c.word_count}</td>
                          <td className="px-2 py-2.5"><NovelStatusBadge status={c.status} /></td>
                          <td className="px-2 py-2.5 text-ink-800 tabular-nums">{c.qa?.scores?.overall ?? c.overall ?? '—'}</td>
                          <td className="px-2 py-2.5"><span className="chip" style={{ background: vm.bg, color: vm.color }}>{vm.label}</span></td>
                          {QA_DIMS.map(k => <td key={k} className="px-2 py-2.5 text-ink-600 tabular-nums">{qaScore(c.qa, k)}</td>)}
                          <td className="px-2 py-2.5 text-ink-600 tabular-nums" title={qaIssueTitle(c.qa)}>{issueCount}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        </div>
      )}

      {idx != null && typeof document !== 'undefined' && createPortal(
        <div className="fixed inset-0 z-[70] grid place-items-center p-4"
          style={{ background: 'rgba(0,0,0,0.72)' }}
          onClick={closeChapter}>
          <div className="bg-ink-100 border border-ink-300/70 w-full max-w-3xl max-h-[90vh] flex flex-col"
            style={{ borderRadius: 'var(--radius-md)' }}
            onClick={e => e.stopPropagation()}>
            <div className="px-5 py-3.5 border-b border-ink-300/70 flex items-start justify-between gap-3">
              <div className="min-w-0">
                <div className="eyebrow">章节内容 · 质检详情</div>
                <div className="flex items-center gap-2 flex-wrap mt-1">
                  <h3 className="headline text-[17px] truncate">第{idx}章 <NovelNameText text={selChapter?.title || ''} names={namesData} useLedgerNames={!namesSkipped} /></h3>
                  {version != null && <span className="chip-soft">v{version}</span>}
                  {selChapter && <NovelStatusBadge status={selChapter.status} />}
                  {dirtyChapter && <span className="chip" style={{ background: 'rgba(var(--status-warn-bg),0.14)', color: 'rgb(var(--status-warn-fg))' }}>未保存</span>}
                </div>
              </div>
              <button className="btn-ghost !p-1.5 shrink-0" onClick={closeChapter} title="关闭" aria-label="关闭章节弹窗">
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round"><path d="M18 6 6 18M6 6l12 12"/></svg>
              </button>
            </div>

            <div className="px-5 py-4 overflow-y-auto space-y-4">
              <div className="flex flex-wrap items-center gap-2">
                <button className="btn-ghost !py-1.5 !px-2.5 text-[12px]" disabled={busy} onClick={() => regenChapter(idx)}>重生成本章</button>
                <button className="btn-ghost !py-1.5 !px-2.5 text-[12px]" disabled={busy} onClick={() => recheckChapter(idx)}>重新质检</button>
                <button className="btn-ghost !py-1.5 !px-2.5 text-[12px]" onClick={editTitle}>修改标题</button>
                <span className="text-[11px] text-ink-500 ml-auto">点击遮罩关闭</span>
              </div>

              <div className="surface px-3 py-2.5">
                <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5">
                  <span className="text-[11px] text-ink-500">本章质检</span>
                  <span className="chip !text-[10.5px]" style={{ background: verdictMeta(chapterQa?.verdict ?? selChapter?.verdict).bg, color: verdictMeta(chapterQa?.verdict ?? selChapter?.verdict).color }}>
                    {verdictMeta(chapterQa?.verdict ?? selChapter?.verdict).label}
                  </span>
                  <span className="text-[10.5px] text-ink-500">综合 <b className="text-[11px] text-ink-800 tabular-nums">{chapterQa?.scores?.overall ?? selChapter?.overall ?? '—'}</b></span>
                  <span className="text-ink-400">·</span>
                  {QA_DIMS.map(k => (
                    <span key={k} className="inline-flex items-center gap-1 text-[10.5px] text-ink-500">
                      {dimLabel(k)} <b className="text-[11px] text-ink-700 tabular-nums">{qaScore(chapterQa, k)}</b>
                    </span>
                  ))}
                </div>
                {chapterQa?.issues?.length ? (
                  <div className="mt-1.5 pt-1.5 border-t border-ink-300/60 max-h-16 overflow-y-auto space-y-1">
                    {chapterQa.issues.map((issue: any, i: number) => (
                      <div key={i} className="text-[10.5px] text-ink-600 leading-relaxed">
                        <span style={{ color: 'rgb(var(--status-warn-fg))' }}>{issue.severity === 'high' ? '严重' : issue.severity === 'medium' ? '中等' : '提示'} · {issueLabel(issue.dimension)}</span>
                        <span className="ml-1.5">{issue.suggestion || issue.evidence || ''}</span>
                      </div>
                    ))}
                  </div>
                ) : null}
              </div>

              {versions.length > 1 && (
                <div className="flex items-center gap-1.5 flex-wrap">
                  <span className="text-[11px] text-ink-500">历史版本</span>
                  {versions.map((v: any) => (
                    <button key={v.version} onClick={() => loadVersion(v.version)} title={`载入 v${v.version}（${v.status}）`}
                      className="chip-soft hover:opacity-80" style={v.version === version ? { borderColor: 'rgba(var(--brand-500),0.6)', color: 'rgb(var(--brand-300))' } : undefined}>v{v.version}</button>
                  ))}
                </div>
              )}

              <textarea className="textarea w-full !min-h-[360px] text-[13.5px] leading-7"
                value={content} onChange={e => setContent(e.target.value)} placeholder="章节正文…" />
              <div className="text-[11px] text-ink-500 tabular-nums">当前 {content.replace(/\s/g, '').length} 字</div>
            </div>

            <div className="px-5 py-3 border-t border-ink-300/70 flex items-center justify-between gap-2">
              <div className="text-[11px] text-ink-500">保存修订会生成新的章节版本</div>
              <div className="flex items-center gap-2">
                <button className="btn-ghost !py-1.5 !px-3 text-[12px]" onClick={closeChapter}>关闭</button>
                <button className="btn-primary !py-1.5 !px-3 text-[12px]" onClick={saveChapter} disabled={!dirtyChapter && version != null}>保存修订</button>
              </div>
            </div>
          </div>
        </div>,
        document.body
      )}

    </div>
  );
}

function Empty({ text }: { text: string }) {
  return (
    <div className="py-14 text-center">
      <div className="inline-flex w-10 h-10 rounded-full items-center justify-center mb-3" style={{ background: 'rgb(var(--ink-200))' }}>
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="rgb(var(--ink-500))" strokeWidth="2" strokeLinecap="round"><path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20" /><path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z" /></svg>
      </div>
      <div className="text-[12.5px] text-ink-500">{text}</div>
    </div>
  );
}

function PanelEditor({ hint, value, onChange, onSave, dirty, names, useLedgerNames }: {
  hint: string;
  value: string;
  onChange: (v: string) => void;
  onSave: () => void;
  dirty: boolean;
  names?: NovelNamesResp | null;
  /** 显式开关：names_skipped=true 时只渲染 label，不显示台账名 */
  useLedgerNames: boolean;
}) {
  const [rawEdit, setRawEdit] = useState(false);
  const hasToken = dramaTextHasToken(value);
  const showRendered = hasToken && !rawEdit;
  return (
    <div className="glass-panel p-4">
      <div className="flex items-center justify-between gap-3 mb-2.5 flex-wrap">
        <div className="text-[11.5px] text-ink-500 flex items-center gap-2">
          {hint}{dirty && <span className="chip" style={{ background: 'rgba(var(--status-warn-bg),0.14)', color: 'rgb(var(--status-warn-fg))' }}>未保存</span>}
        </div>
        <button className="btn-primary !py-1.5 !px-3 text-[12px]" onClick={onSave}>保存</button>
      </div>
      {showRendered ? (
        <div className="space-y-1.5" data-novel-json-preview>
          <div className="input-base w-full whitespace-pre-wrap break-words text-[12.5px] leading-6 text-ink-600 !min-h-[200px] max-h-[460px] overflow-y-auto"
            style={{ fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace' }}>
            <NovelNameText text={value} names={names} useLedgerNames={useLedgerNames} />
          </div>
          <div className="flex items-center gap-2 flex-wrap text-[10.5px] text-ink-500">
            <span>含占位符的字段按已选名渲染展示；原文保留占位符模板</span>
            <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]"
              onClick={() => setRawEdit(true)}>编辑原文</button>
          </div>
        </div>
      ) : (
        <>
          <textarea className="textarea w-full !min-h-[460px] text-[12.5px] leading-6" style={{ fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace' }}
            value={value} onChange={e => onChange(e.target.value)} />
          {hasToken && (
            <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px] mt-1.5"
              onClick={() => setRawEdit(false)}>返回渲染展示</button>
          )}
        </>
      )}
    </div>
  );
}
