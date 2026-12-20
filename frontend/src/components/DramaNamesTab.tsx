'use client';

import { useEffect, useMemo, useState, type CSSProperties } from 'react';
import { createPortal } from 'react-dom';
import { api } from '@/lib/api';
import { INVALIDATION_DECISIONS, type InvalidationDecision } from '@/lib/drama';
import { useDramaNames } from '@/lib/useDramaNames';
import { KIND_LABELS } from '@/lib/placeholder';
import { namingCandidateTags } from '@/lib/naming';
import {
  buildRenameResolveRequests, dramaAdoptTargets, dramaNameErrorText, dramaNextBatch,
  dramaSelectRequiresConfirm, dramaSlotGenerateDisabled, dramaSlotLockActionDisabled,
  dramaSlotSelectDisabled, dramaUnresolvedSlots, renameConfirmView,
  type DramaNameSlot, type DramaRenameConfirmView,
} from '@/lib/dramaNames';

type Push = (kind: 'success' | 'error' | 'info', title: string, detail?: string) => void;

interface CandidateOverride {
  list: any[];
  nextBatch: number;
  batch: number;
  loading: boolean;
  error: string;
}

const EMPTY_OVERRIDE: CandidateOverride = { list: [], nextBatch: 1, batch: 0, loading: false, error: '' };

function kindLabelOf(slot: DramaNameSlot): string {
  return slot.kind_label || KIND_LABELS[String(slot.kind || '').toUpperCase()] || slot.kind || '未分类';
}

function warnStyle(): CSSProperties {
  return { background: 'rgba(var(--status-warn-bg),0.08)', border: '1px solid rgba(var(--status-warn-bg),0.35)', color: 'rgb(var(--status-warn-fg))' };
}
function infoStyle(): CSSProperties {
  return { background: 'rgba(var(--status-info-bg),0.07)', border: '1px solid rgba(var(--status-info-bg),0.3)', color: 'rgb(var(--status-info-fg))' };
}
function errorStyle(): CSSProperties {
  return { background: 'rgba(var(--status-error-bg),0.08)', border: '1px solid rgba(var(--status-error-bg),0.35)', color: 'rgb(var(--status-error-fg))' };
}

function RenameConfirmDialog({
  view, resp, resolvedIds, onResolved, onClose, push,
}: {
  view: DramaRenameConfirmView;
  resp: Record<string, any>;
  resolvedIds: number[];
  onResolved: (ids: number[]) => void;
  onClose: () => void;
  push: Push;
}) {
  const [decision, setDecision] = useState<InvalidationDecision>('keep_all');
  const [selectedEps, setSelectedEps] = useState<string[]>([]);
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape' && !busy) onClose(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [busy, onClose]);

  const pendingCount = view.invalidationIds.filter(id => !resolvedIds.includes(id)).length;

  const confirm = async () => {
    if (busy) return;
    setError('');
    if (decision === 'discard_selected' && !selectedEps.length) {
      setError('请至少选择一集');
      return;
    }
    const built = buildRenameResolveRequests(resp, decision, selectedEps, note);
    if (!built.ok) { setError(built.error); return; }
    const todo = built.requests.filter(r => !resolvedIds.includes(r.id));
    if (!todo.length) { onClose(); return; }
    setBusy(true);
    const solved: number[] = [];
    const errs: string[] = [];
    for (const req of todo) {
      try {
        await api.dramaResolveInvalidation(req.id, req.body);
        solved.push(req.id);
      } catch (e) {
        errs.push(dramaNameErrorText(e));
      }
    }
    setBusy(false);
    if (solved.length) onResolved(solved);
    if (errs.length) {
      setError(`${errs.length} 条失效处理失败：${errs.join('；')}`);
      return;
    }
    push('success', '已处理失效', decision === 'keep_all'
      ? '下游产物全部保留'
      : decision === 'discard_all' ? '受影响集/镜已全部作废' : `已作废 ${selectedEps.length} 集`);
    onClose();
  };

  const content = (
    <div className="fixed inset-0 z-[95] flex items-center justify-center p-3"
      style={{ background: 'rgba(0,0,0,0.62)' }}
      role="dialog" aria-modal="true" aria-label="改名确认" data-rename-confirm>
      <div className="glass-panel w-full max-w-lg max-h-[86vh] overflow-y-auto p-4 space-y-3"
        onClick={e => e.stopPropagation()}>
        <div className="text-[14px] font-semibold text-white">确认改名影响</div>
        <div className="text-[12px] text-ink-600 leading-6">{view.title}</div>
        <div className="rounded-lg px-3 py-2 text-[12px] leading-6" style={warnStyle()}>
          {view.message}
        </div>
        {view.episodeIds.length > 0 && (
          <div className="text-[11px] text-ink-500 leading-5 break-words">
            受影响集：{view.episodeIds.join('、')}
          </div>
        )}
        {pendingCount > 0 ? (
          <>
            <div className="space-y-1.5">
              {INVALIDATION_DECISIONS.map(o => (
                <label key={o.key} className="flex items-start gap-2 text-[11.5px] text-ink-600 cursor-pointer">
                  <input type="radio" name="drama-name-rename-decision" className="mt-0.5"
                    checked={decision === o.key} onChange={() => setDecision(o.key)} />
                  <span>
                    <span className="text-white">{o.label}</span>
                    <span className="block text-[10.5px] text-ink-500">{o.desc}</span>
                  </span>
                </label>
              ))}
            </div>
            {decision === 'discard_selected' && view.episodeIds.length > 0 && (
              <div className="flex flex-wrap gap-2 text-[11px] text-ink-600">
                {view.episodeIds.map(id => (
                  <label key={id} className="flex items-center gap-1 break-all">
                    <input type="checkbox" checked={selectedEps.includes(id)}
                      onChange={e => setSelectedEps(prev => e.target.checked ? [...prev, id] : prev.filter(x => x !== id))} />
                    {id}
                  </label>
                ))}
              </div>
            )}
            <input className="input-base text-[11.5px]" placeholder="处理说明（可选）"
              value={note} maxLength={512} onChange={e => setNote(e.target.value)} />
          </>
        ) : (
          <div className="text-[11.5px] text-ink-500">没有待处理的失效项。</div>
        )}
        {error && (
          <div className="text-[11px] break-words" style={{ color: 'rgb(var(--status-error-fg))' }}>{error}</div>
        )}
        <div className="flex items-center gap-2 justify-end flex-wrap">
          <button type="button" className="btn-ghost !py-1 !px-2.5 text-[11.5px]" disabled={busy}
            onClick={onClose}>{pendingCount > 0 ? '稍后处理' : '知道了'}</button>
          {pendingCount > 0 && (
            <button type="button" className="btn-primary !py-1 !px-3 text-[11.5px]" disabled={busy}
              onClick={() => void confirm()}>{busy ? '提交中…' : '确定'}</button>
          )}
        </div>
      </div>
    </div>
  );
  if (typeof document === 'undefined') return null;
  return createPortal(content, document.body);
}

/**
 * 漫剧全局工作区「起名」标签（W405；后端 W399）。
 * 状态全部以 GET /api/drama/projects/{id}/names 的真实字段为准：
 * has_slots / names_skipped / naming_enabled / slots[].candidates / next_batch / count_supported。
 * 首次采用的写操作只发生在用户点击「采用推荐名」之后，不在挂载时静默写。
 */
export default function DramaNamesTab({ dramaId, push }: { dramaId: string; push: Push }) {
  const { data, loading, error, refresh } = useDramaNames(dramaId, { candidates: 5 });
  const [slotCand, setSlotCand] = useState<Record<string, CandidateOverride>>({});
  const [busySlot, setBusySlot] = useState<Record<string, boolean>>({});
  const [rowError, setRowError] = useState<Record<string, string>>({});
  const [handOpen, setHandOpen] = useState<Record<string, boolean>>({});
  const [handValue, setHandValue] = useState<Record<string, string>>({});
  const [skipBusy, setSkipBusy] = useState(false);
  const [adoptBusy, setAdoptBusy] = useState(false);
  const [adoptProgress, setAdoptProgress] = useState('');
  const [actionError, setActionError] = useState('');
  const [rename, setRename] = useState<{ view: DramaRenameConfirmView; resp: Record<string, any>; resolvedIds: number[] } | null>(null);

  useEffect(() => {
    setSlotCand({}); setRowError({}); setHandOpen({}); setHandValue({}); setActionError(''); setRename(null);
  }, [dramaId]);

  const slots = data?.slots || [];
  const groups = useMemo(() => {
    const out: { kind: string; label: string; slots: DramaNameSlot[] }[] = [];
    for (const s of slots) {
      const kind = String(s.kind || '');
      let g = out.find(x => x.kind === kind);
      if (!g) { g = { kind, label: kindLabelOf(s), slots: [] }; out.push(g); }
      g.slots.push(s);
    }
    return out;
  }, [slots]);

  const unresolved = dramaUnresolvedSlots(data);
  const adoptTargets = dramaAdoptTargets(data);
  const namedCount = slots.filter(s => String(s.name ?? '').trim()).length;

  const reload = async () => {
    await refresh();
    setSlotCand({});
  };

  const overrideFor = (slot: DramaNameSlot): CandidateOverride => {
    const o = slotCand[slot.slot];
    if (o) return o;
    return {
      ...EMPTY_OVERRIDE,
      list: Array.isArray(slot.candidates) ? slot.candidates : [],
      nextBatch: Number(slot.next_batch ?? 1),
      error: slot.candidate_error ? `候选生成失败：${slot.candidate_error}` : '',
    };
  };

  const loadBatch = async (slot: DramaNameSlot, batchOverride?: number) => {
    if (!data || dramaSlotGenerateDisabled(data, slot)) return;
    const cur = overrideFor(slot);
    const batch = batchOverride != null ? batchOverride : cur.nextBatch;
    setRowError(prev => ({ ...prev, [slot.slot]: '' }));
    setSlotCand(prev => ({
      ...prev,
      [slot.slot]: { ...cur, loading: true, error: '', batch },
    }));
    try {
      const resp = await api.dramaNameCandidates(dramaId, slot.slot, batch, 5);
      const list = Array.isArray(resp.candidates) ? resp.candidates : [];
      setSlotCand(prev => ({
        ...prev,
        [slot.slot]: {
          list,
          nextBatch: dramaNextBatch(Number(resp.batch ?? batch), resp),
          batch: Number(resp.batch ?? batch),
          loading: false,
          error: '',
        },
      }));
    } catch (e) {
      const msg = dramaNameErrorText(e);
      setSlotCand(prev => ({
        ...prev,
        [slot.slot]: { ...cur, loading: false, error: msg },
      }));
      push('error', '候选获取失败', msg);
    }
  };

  const doSelect = async (slot: DramaNameSlot, rawName: string): Promise<boolean> => {
    if (!data || dramaSlotSelectDisabled(data, slot)) return false;
    const name = String(rawName ?? '').trim();
    if (!name) {
      setRowError(prev => ({ ...prev, [slot.slot]: '请输入名字' }));
      return false;
    }
    setBusySlot(prev => ({ ...prev, [slot.slot]: true }));
    setRowError(prev => ({ ...prev, [slot.slot]: '' }));
    setActionError('');
    try {
      const resp = await api.dramaNameSelect(dramaId, slot.slot, name);
      if (dramaSelectRequiresConfirm(resp)) {
        setRename({ view: renameConfirmView(resp, slot.label), resp, resolvedIds: [] });
      } else {
        push('success', '已选定名字', `${slot.label || slot.slot} → ${name}`);
      }
      await reload();
      return true;
    } catch (e) {
      const msg = dramaNameErrorText(e);
      setRowError(prev => ({ ...prev, [slot.slot]: msg }));
      push('error', '选名失败', msg);
      return false;
    } finally {
      setBusySlot(prev => ({ ...prev, [slot.slot]: false }));
    }
  };

  const doLock = async (slot: DramaNameSlot, locked: boolean) => {
    if (!data || dramaSlotLockActionDisabled(data, slot)) return;
    setBusySlot(prev => ({ ...prev, [slot.slot]: true }));
    setRowError(prev => ({ ...prev, [slot.slot]: '' }));
    try {
      await api.dramaNameLock(dramaId, slot.slot, locked);
      push('success', locked ? '已锁定' : '已解锁', slot.label || slot.slot);
      await reload();
    } catch (e) {
      const msg = dramaNameErrorText(e);
      setRowError(prev => ({ ...prev, [slot.slot]: msg }));
      push('error', locked ? '锁定失败' : '解锁失败', msg);
    } finally {
      setBusySlot(prev => ({ ...prev, [slot.slot]: false }));
    }
  };

  const submitHand = async (slot: DramaNameSlot) => {
    const ok = await doSelect(slot, handValue[slot.slot] || '');
    if (ok) {
      setHandValue(prev => ({ ...prev, [slot.slot]: '' }));
      setHandOpen(prev => ({ ...prev, [slot.slot]: false }));
    }
  };

  const doSkip = async (skipped: boolean) => {
    if (skipBusy) return;
    if (skipped && typeof window !== 'undefined' && !window.confirm(
      '跳过后后续大纲/剧本由模型自行起名，导出不受占位符限制；已有台账名字保留。确定跳过？',
    )) return;
    setSkipBusy(true);
    setActionError('');
    try {
      await api.dramaNameSkip(dramaId, skipped);
      await reload();
      push('success', skipped ? '已跳过着名' : '已取消跳过', skipped ? '后续由模型自行起名' : '已补齐缺失槽位的推荐名');
    } catch (e) {
      const msg = dramaNameErrorText(e);
      setActionError(msg);
      push('error', skipped ? '跳过失败' : '取消跳过失败', msg);
    } finally {
      setSkipBusy(false);
    }
  };

  /** 只在点击后逐个调用 select 采用首个候选；挂载/刷新不会自动写 */
  const adoptRecommended = async () => {
    if (adoptBusy || !data) return;
    const targets = dramaAdoptTargets(data);
    if (!targets.length) return;
    setAdoptBusy(true);
    setActionError('');
    let okCount = 0;
    const failures: string[] = [];
    for (let i = 0; i < targets.length; i++) {
      const t = targets[i];
      setAdoptProgress(`${i + 1}/${targets.length}`);
      try {
        const resp = await api.dramaNameSelect(dramaId, t.slot, t.name);
        if (dramaSelectRequiresConfirm(resp)) {
          setRename({ view: renameConfirmView(resp, t.label), resp, resolvedIds: [] });
        }
        okCount++;
      } catch (e) {
        failures.push(`${t.label}：${dramaNameErrorText(e)}`);
      }
    }
    setAdoptProgress('');
    setAdoptBusy(false);
    await reload();
    if (okCount) {
      push('success', '已采用推荐名', `成功 ${okCount} 个${failures.length ? `，失败 ${failures.length} 个` : ''}`);
    }
    if (failures.length) setActionError(`部分槽位采用失败：${failures.join('；')}`);
  };

  /* ---------------- 加载 / 错误 / 空态 ---------------- */
  if (loading && !data) {
    return (
      <div className="glass-panel p-5 space-y-3" data-names-loading>
        <div className="skeleton h-6 w-40" />
        <div className="skeleton h-20 w-full" />
        <div className="skeleton h-20 w-full" />
      </div>
    );
  }
  if (error && !data) {
    return (
      <div className="glass-panel p-8 text-center" data-names-error>
        <div className="text-[13px] text-ink-700">起名状态读取失败</div>
        <div className="text-[12px] text-ink-500 mt-1 break-words">{error}</div>
        <button type="button" className="btn-ghost mt-3" onClick={() => { void reload(); }}>重试</button>
      </div>
    );
  }
  if (!data) {
    return (
      <div className="glass-panel p-8 text-center" data-names-empty>
        <div className="text-[12.5px] text-ink-500">暂无起名数据</div>
        <button type="button" className="btn-ghost mt-3" onClick={() => { void reload(); }}>重新读取</button>
      </div>
    );
  }

  if (!data.has_slots) {
    return (
      <div className="space-y-3" data-names-no-slots>
        <div className="glass-panel p-4 sm:p-5 space-y-2">
          <div className="text-[12.5px] font-semibold text-white">起名</div>
          <div className="rounded-lg px-3 py-2.5 text-[12px] leading-6" style={infoStyle()}>
            该项目未带起名槽位（旧灵感/旧项目），沿用原有流程
          </div>
        </div>
      </div>
    );
  }

  const skipped = data.skipped || data.names_skipped;

  return (
    <div className="space-y-4 min-w-0" data-names-tab>
      <div className="glass-panel p-4 sm:p-5 space-y-3">
        <div className="flex items-start justify-between gap-3 flex-wrap">
          <div className="min-w-0">
            <div className="text-[12.5px] font-semibold text-white">起名</div>
            <div className="text-[11.5px] text-ink-500 mt-1 leading-5">
              为项目里的专名槽位选定名字；未命名的槽位在项目字段中显示为占位标签。
              改名不会自动替换已生成文本。
            </div>
          </div>
          <button type="button" className="btn-ghost !py-1 !px-2.5 text-[11.5px] shrink-0"
            disabled={loading || skipBusy || adoptBusy}
            onClick={() => { void reload(); }}>{loading ? '刷新中…' : '刷新'}</button>
        </div>

        {error && (
          <div className="rounded-lg px-3 py-2 text-[11.5px] flex items-center gap-2 flex-wrap" style={errorStyle()}>
            <span className="flex-1 min-w-0 break-words">刷新失败：{error}</span>
            <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]" onClick={() => { void reload(); }}>重试</button>
          </div>
        )}

        {skipped && (
          <div className="rounded-lg px-3 py-2.5 text-[12px] leading-6 flex items-center gap-2 flex-wrap" style={warnStyle()} data-names-skipped>
            <span className="flex-1 min-w-0">已跳过着名：后续大纲/剧本由模型自行起名，导出不受占位符限制</span>
            <button type="button" className="btn-ghost !py-1 !px-2.5 text-[11px] shrink-0"
              disabled={skipBusy || adoptBusy}
              onClick={() => { void doSkip(false); }}>{skipBusy ? '处理中…' : '取消跳过'}</button>
          </div>
        )}

        {!data.naming_enabled && (
          <div className="rounded-lg px-3 py-2.5 text-[12px] leading-6" style={warnStyle()} data-names-disabled>
            <div className="font-medium">起名生成已关闭</div>
            <div className="text-[11.5px] mt-0.5">已有台账名字仍会显示并用于导出；生成候选、换批与选名已禁用。</div>
          </div>
        )}

        {actionError && (
          <div className="rounded-lg px-3 py-2 text-[11.5px] break-words" style={errorStyle()}>{actionError}</div>
        )}

        <div className="flex items-center gap-2 flex-wrap text-[11.5px] text-ink-500" data-names-summary>
          <span>槽位 {slots.length}</span>
          <span>· 已命名 {namedCount}</span>
          <span>· 未命名 {unresolved.length}</span>
          {unresolved.length > 0 && (
            <span className="chip-soft chip !py-0.5" data-names-unresolved>还有 {unresolved.length} 个未命名</span>
          )}
          <span className="flex-1" />
          {unresolved.length > 0 && data.naming_enabled && !skipped && (
            <button type="button" className="btn-primary !py-1 !px-3 text-[11.5px]"
              data-adopt-recommended
              disabled={adoptBusy || !adoptTargets.length}
              title={adoptTargets.length ? '逐个槽位采用当前首个推荐名（首次起名不会产生失效）' : '暂无推荐候选，可换一批或手填'}
              onClick={() => { void adoptRecommended(); }}>
              {adoptBusy ? `正在采用推荐名（${adoptProgress}）…` : '采用推荐名'}
            </button>
          )}
          {!skipped && (
            <button type="button" className="btn-ghost !py-1 !px-2.5 text-[11.5px]"
              data-skip-names
              disabled={skipBusy || adoptBusy}
              onClick={() => { void doSkip(true); }}>{skipBusy ? '处理中…' : '跳过起名'}</button>
          )}
        </div>
      </div>

      {slots.length === 0 ? (
        <div className="glass-panel p-8 text-center text-[12.5px] text-ink-500" data-names-empty-slots>
          项目没有可用的起名槽位
        </div>
      ) : groups.map(group => (
        <div key={group.kind || 'other'} className="space-y-2.5" data-name-group={group.kind || 'other'}>
          <div className="flex items-center gap-2 flex-wrap">
            <div className="text-[12px] font-semibold text-white">{group.label}</div>
            <span className="chip-soft chip !py-0.5">{group.slots.length}</span>
          </div>
          {group.slots.map(slot => {
            const cand = overrideFor(slot);
            const currentName = String(slot.name ?? '').trim();
            const selectDisabled = dramaSlotSelectDisabled(data, slot);
            const genDisabled = dramaSlotGenerateDisabled(data, slot);
            const lockDisabled = dramaSlotLockActionDisabled(data, slot);
            const busy = !!busySlot[slot.slot];
            const rowMsg = rowError[slot.slot] || '';
            const countUnsupported = slot.count_supported === false;
            return (
              <div key={slot.slot} className="glass-panel p-3.5 space-y-2.5 min-w-0" data-name-slot={slot.slot}>
                <div className="flex items-start justify-between gap-2 flex-wrap">
                  <div className="flex items-center gap-1.5 flex-wrap min-w-0">
                    <span className="text-[12.5px] font-medium text-white break-words">{slot.label || slot.slot}</span>
                    <span className="chip-soft chip !py-0.5">{slot.slot}</span>
                    <span className="chip-soft chip !py-0.5">{kindLabelOf(slot)}</span>
                    {slot.locked && (
                      <span className="chip !py-0.5" style={warnStyle()} data-name-locked>已锁定</span>
                    )}
                  </div>
                  <div className="flex items-center gap-1.5 shrink-0">
                    {currentName ? (
                      <span className="chip !py-0.5 text-white" data-current-name
                        style={{ background: 'rgb(var(--brand-600))', border: '1px solid rgb(var(--brand-700))' }}>
                        当前：{currentName}
                      </span>
                    ) : (
                      <span className="chip !py-0.5" data-current-name="none"
                        style={{ background: 'rgba(var(--status-muted-bg),0.10)', border: '1px dashed rgb(var(--ink-400))', color: 'rgb(var(--ink-600))' }}>
                        待命名
                      </span>
                    )}
                  </div>
                </div>

                {countUnsupported && (
                  <div className="rounded-lg px-2.5 py-2 text-[11px] leading-5" style={warnStyle()} data-count-unsupported>
                    {slot.warning || `该槽位 count=${slot.count ?? '?'}，暂不支持多名字`}
                  </div>
                )}

                {!countUnsupported && (
                  <>
                    {slot.locked && (
                      <div className="text-[11px] text-ink-500">已锁定：先解锁再更换名字。</div>
                    )}
                    {rowMsg && (
                      <div className="rounded-lg px-2.5 py-2 text-[11px] leading-5 break-words" style={errorStyle()} data-slot-error={slot.slot}>
                        {rowMsg}
                      </div>
                    )}
                    {cand.error && (
                      <div className="rounded-lg px-2.5 py-2 text-[11px] leading-5 flex items-center gap-2 flex-wrap" style={errorStyle()} data-candidates-error={slot.slot}>
                        <span className="flex-1 min-w-0 break-words">{cand.error}</span>
                        <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]"
                          disabled={genDisabled || busy || cand.loading}
                          onClick={() => { void loadBatch(slot, 0); }}>重试候选</button>
                      </div>
                    )}

                    {cand.list.length > 0 ? (
                      <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 min-w-0">
                        {cand.list.map((c, i) => {
                          const cname = String(c?.name ?? '').trim();
                          if (!cname) return null;
                          const tags = namingCandidateTags(c);
                          const isCurrent = cname === currentName;
                          return (
                            <div key={`${cname}-${i}`} className="rounded-lg px-2.5 py-2 min-w-0"
                              style={{ background: 'rgba(var(--ink-200),0.55)', border: '1px solid rgb(var(--ink-300))' }}
                              data-candidate-name={cname}>
                              <div className="flex items-baseline gap-2 flex-wrap min-w-0">
                                <span className="text-[14px] text-white font-medium break-words">{cname}</span>
                                {c?.pinyin && <span className="text-[10.5px] text-ink-500 break-all">{String(c.pinyin)}</span>}
                              </div>
                              {tags.length > 0 && (
                                <div className="flex flex-wrap gap-1 mt-1">
                                  {tags.slice(0, 6).map((t, j) => (
                                    <span key={j} className="chip-soft chip !py-0 !px-1.5 text-[10px]">{t}</span>
                                  ))}
                                </div>
                              )}
                              {c?.why && <div className="text-[10.5px] text-ink-500 mt-1 leading-5 break-words">{String(c.why)}</div>}
                              <div className="mt-1.5">
                                <button type="button" className={`${isCurrent ? 'btn-ghost' : 'btn-primary'} !py-1 !px-2 text-[11px]`}
                                  data-select-candidate={cname}
                                  disabled={selectDisabled || busy || isCurrent}
                                  title={slot.locked ? '已锁定，先解锁再更换名字'
                                    : !data.naming_enabled ? '起名生成已关闭'
                                      : skipped ? '已跳过着名' : undefined}
                                  onClick={() => { void doSelect(slot, cname); }}>
                                  {isCurrent ? '当前名字' : busy ? '提交中…' : '选定'}
                                </button>
                              </div>
                            </div>
                          );
                        })}
                      </div>
                    ) : (
                      !cand.loading && !cand.error && (
                        <div className="text-[11.5px] text-ink-500">
                          {slot.locked ? '已锁定，暂无候选' : skipped ? '已跳过着名，无候选' : !data.naming_enabled ? '起名生成已关闭，无候选' : '暂无候选，可换一批或手填'}
                        </div>
                      )
                    )}

                    {cand.loading && (
                      <div className="text-[11px] text-ink-500">正在获取候选…</div>
                    )}

                    <div className="flex items-center gap-1.5 flex-wrap">
                      <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]"
                        data-change-batch={slot.slot}
                        disabled={genDisabled || busy || cand.loading}
                        title={slot.locked ? '已锁定，先解锁再更换名字'
                          : !data.naming_enabled ? '起名生成已关闭'
                            : skipped ? '已跳过着名' : undefined}
                        onClick={() => { void loadBatch(slot); }}>{cand.loading ? '获取中…' : '换一批'}</button>
                      <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]"
                        data-handfill-toggle={slot.slot}
                        disabled={selectDisabled || busy}
                        onClick={() => setHandOpen(prev => ({ ...prev, [slot.slot]: !prev[slot.slot] }))}>
                        {handOpen[slot.slot] ? '收起手填' : '手填'}
                      </button>
                      <span className="flex-1" />
                      <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]"
                        data-lock-toggle={slot.slot}
                        disabled={lockDisabled || busy}
                        title={lockDisabled ? '先选定名字再锁定' : (slot.locked ? '解锁后允许更换名字' : '锁定后不允许改名')}
                        onClick={() => { void doLock(slot, !slot.locked); }}>
                        {busy ? '处理中…' : slot.locked ? '解锁' : '锁定'}
                      </button>
                    </div>

                    {handOpen[slot.slot] && (
                      <div className="flex items-center gap-1.5 flex-wrap" data-handfill-row={slot.slot}>
                        <input className="input-base !py-1.5 !px-2.5 text-[12px] flex-1 min-w-[140px]"
                          data-handfill-input={slot.slot}
                          placeholder="输入新名字"
                          value={handValue[slot.slot] || ''}
                          maxLength={64}
                          disabled={selectDisabled || busy}
                          onChange={e => setHandValue(prev => ({ ...prev, [slot.slot]: e.target.value }))}
                          onKeyDown={e => {
                            if (e.key === 'Enter') { e.preventDefault(); void submitHand(slot); }
                          }} />
                        <button type="button" className="btn-primary !py-1 !px-2.5 text-[11px]"
                          data-handfill-submit={slot.slot}
                          disabled={selectDisabled || busy}
                          onClick={() => { void submitHand(slot); }}>{busy ? '提交中…' : '确认手填'}</button>
                        <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]"
                          disabled={busy}
                          onClick={() => setHandOpen(prev => ({ ...prev, [slot.slot]: false }))}>取消</button>
                      </div>
                    )}
                  </>
                )}
              </div>
            );
          })}
        </div>
      ))}

      {rename && (
        <RenameConfirmDialog
          view={rename.view}
          resp={rename.resp}
          resolvedIds={rename.resolvedIds}
          onResolved={ids => {
            setRename(prev => prev ? { ...prev, resolvedIds: [...prev.resolvedIds, ...ids] } : prev);
          }}
          onClose={() => setRename(null)}
          push={push}
        />
      )}
    </div>
  );
}
