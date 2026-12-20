'use client';

import { useEffect, useMemo, useRef, useState, type CSSProperties } from 'react';
import { createPortal } from 'react-dom';
import { api } from '@/lib/api';
import { KIND_LABELS } from '@/lib/placeholder';
import { namingCandidateTags } from '@/lib/naming';
import { useNovelNames } from '@/lib/useNovelNames';
import {
  novelAdoptTargets, novelNameErrorText, novelNextBatch,
  novelNamesAction, novelStageButtonLabel,
  novelNamedCount, novelUnsupportedSlots,
  novelRenameConfirmView, novelRenameNotice, novelSelectConfirmedOk, novelSelectNeedsConfirm,
  novelSlotGenerateDisabled, novelSlotLockActionDisabled, novelSlotSelectDisabled,
  novelUnresolvedSlots, type NovelNameSlot, type NovelRenameConfirmView,
} from '@/lib/novelNames';

type Push = (kind: 'success' | 'error' | 'info', title: string, detail?: string) => void;

interface CandidateOverride {
  list: any[];
  nextBatch: number;
  batch: number;
  loading: boolean;
  error: string;
}

const EMPTY_OVERRIDE: CandidateOverride = { list: [], nextBatch: 1, batch: 0, loading: false, error: '' };

function kindLabelOf(slot: NovelNameSlot): string {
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

/** 改名两段确认弹窗：只有点击「确定改名」才发第二次带 confirm:true 的请求；取消不发 */
function NovelRenameDialog({
  jobId, rename, onClose, onConfirmed, push,
}: {
  jobId: string;
  rename: { slot: string; name: string; label: string; view: NovelRenameConfirmView };
  onClose: () => void;
  onConfirmed: (slot: string) => Promise<void>;
  push: Push;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape' && !busy) onClose(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [busy, onClose]);

  const confirm = async () => {
    if (busy) return;
    setBusy(true); setError('');
    try {
      const resp = await api.novelNameSelect(jobId, rename.slot, rename.name, { confirm: true });
      if (!novelSelectConfirmedOk(resp)) {
        setError('后端未确认改名生效，请稍后重试');
        return;
      }
      const notice = novelRenameNotice(resp, rename.label);
      push('success', '改名已生效', notice ? notice.replace(/^改名已生效：/, '') : `${rename.label} → ${rename.name}`);
      await onConfirmed(rename.slot);
      onClose();
    } catch (e) {
      setError(novelNameErrorText(e));
    } finally {
      setBusy(false);
    }
  };

  const content = (
    <div className="fixed inset-0 z-[95] flex items-center justify-center p-3"
      style={{ background: 'rgba(0,0,0,0.62)' }}
      role="dialog" aria-modal="true" aria-label="确认改名影响" data-novel-rename-confirm>
      <div className="glass-panel w-full max-w-lg max-h-[86vh] overflow-y-auto p-4 space-y-3" onClick={e => e.stopPropagation()}>
        <div className="text-[14px] font-semibold text-white">确认改名影响</div>
        <div className="text-[12px] text-ink-600 leading-6">{rename.view.title}</div>
        <div className="rounded-lg px-3 py-2 text-[12px] leading-6" style={warnStyle()}>
          {rename.view.message}
        </div>
        {rename.view.chapterIdxs.length > 0 && (
          <div className="text-[11px] text-ink-500 leading-5 break-words" data-affected-chapters>
            受影响章节：{rename.view.chapterIdxs.map(i => `第 ${i} 章`).join('、')}
          </div>
        )}
        {rename.view.outlinePaths.length > 0 && (
          <div className="text-[11px] text-ink-500 leading-5 break-words max-h-[120px] overflow-y-auto" data-affected-outline>
            受影响大纲：{rename.view.outlinePaths.slice(0, 20).join('、')}
            {rename.view.outlinePaths.length > 20 ? ` 等 ${rename.view.outlinePaths.length} 条` : ''}
          </div>
        )}
        {rename.view.updatedCharacters.length > 0 && (
          <div className="text-[11px] text-ink-500 leading-5 break-words">
            将同步角色名：{rename.view.updatedCharacters.map(c => c.name || '').filter(Boolean).join('、') || `${rename.view.updatedCharacters.length} 个角色`}
          </div>
        )}
        {error && <div className="text-[11px] break-words" style={{ color: 'rgb(var(--status-error-fg))' }}>{error}</div>}
        <div className="flex items-center gap-2 justify-end flex-wrap">
          <button type="button" className="btn-ghost !py-1 !px-2.5 text-[11.5px]" disabled={busy}
            onClick={onClose}>取消</button>
          <button type="button" className="btn-primary !py-1 !px-3 text-[11.5px]" disabled={busy}
            onClick={() => { void confirm(); }}>{busy ? '提交中…' : '确定改名'}</button>
        </div>
      </div>
    </div>
  );
  if (typeof document === 'undefined') return null;
  return createPortal(content, document.body);
}

/**
 * 小说任务页「起名」阶段（W408；后端 W405）。
 * 状态全部以 GET /api/novel/jobs/{id}/names 的真实字段为准；
 * 改名两段确认：先 POST select {name}；applied===false && requires_confirm 时弹确认框，
 * 点「确定改名」才发同一请求 + confirm:true；取消不发。旧版直接生效则按现状更新并提示受影响集。
 * 首次采用的写操作只在用户点击「采用推荐名」/「生成推荐名」后发生，不在挂载时静默写。
 */
export default function NovelNamesTab({
  jobId, push, refreshKey, onChanged, onRunStage, stageBusy = false, stageRunning = false, currentStage,
}: {
  jobId: string;
  push: Push;
  /** 父级状态签名变化时重新读取 names（阶段任务完成后能刷新） */
  refreshKey?: string;
  onChanged?: () => void;
  onRunStage?: () => void;
  /** 任务正在运行/排队或本地提交中：禁用「重新起名/生成推荐名」 */
  stageBusy?: boolean;
  stageRunning?: boolean;
  currentStage?: string;
}) {
  const { data, loading, error, refresh } = useNovelNames(jobId, { candidates: 5 });
  const [slotCand, setSlotCand] = useState<Record<string, CandidateOverride>>({});
  const [busySlot, setBusySlot] = useState<Record<string, boolean>>({});
  const [rowError, setRowError] = useState<Record<string, string>>({});
  const [handOpen, setHandOpen] = useState<Record<string, boolean>>({});
  const [handValue, setHandValue] = useState<Record<string, string>>({});
  const [skipBusy, setSkipBusy] = useState(false);
  const [adoptBusy, setAdoptBusy] = useState(false);
  const [adoptProgress, setAdoptProgress] = useState('');
  const [actionError, setActionError] = useState('');
  const [rename, setRename] = useState<{ slot: string; name: string; label: string; view: NovelRenameConfirmView } | null>(null);
  const firstRefresh = useRef(true);

  useEffect(() => {
    setSlotCand({}); setRowError({}); setHandOpen({}); setHandValue({}); setActionError(''); setRename(null);
  }, [jobId]);

  useEffect(() => {
    if (firstRefresh.current) { firstRefresh.current = false; return; }
    void refresh();
    setSlotCand({});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [refreshKey]);

  const slots = data?.slots || [];
  const groups = useMemo(() => {
    const out: { kind: string; label: string; slots: NovelNameSlot[] }[] = [];
    for (const s of slots) {
      const kind = String(s.kind || '');
      let g = out.find(x => x.kind === kind);
      if (!g) { g = { kind, label: kindLabelOf(s), slots: [] }; out.push(g); }
      g.slots.push(s);
    }
    return out;
  }, [slots]);

  const unresolved = novelUnresolvedSlots(data);
  const unsupported = novelUnsupportedSlots(data);
  const adoptTargets = novelAdoptTargets(data);
  const namedCount = novelNamedCount(data);
  const stageLabel = novelStageButtonLabel(data);
  const stageAction = novelNamesAction(data);

  const reload = async () => {
    await refresh();
    setSlotCand({});
  };

  const overrideFor = (slot: NovelNameSlot): CandidateOverride => {
    const o = slotCand[slot.slot];
    if (o) return o;
    return {
      ...EMPTY_OVERRIDE,
      list: Array.isArray(slot.candidates) ? slot.candidates : [],
      nextBatch: Number(slot.next_batch ?? 1),
      error: slot.candidate_error ? `候选生成失败：${slot.candidate_error}` : '',
    };
  };

  const loadBatch = async (slot: NovelNameSlot, batchOverride?: number) => {
    if (!data || novelSlotGenerateDisabled(data, slot)) return;
    const cur = overrideFor(slot);
    const batch = batchOverride != null ? batchOverride : cur.nextBatch;
    setRowError(prev => ({ ...prev, [slot.slot]: '' }));
    setSlotCand(prev => ({ ...prev, [slot.slot]: { ...cur, loading: true, error: '', batch } }));
    try {
      const resp = await api.novelNameCandidates(jobId, slot.slot, batch, 5);
      const list = Array.isArray(resp.candidates) ? resp.candidates : [];
      setSlotCand(prev => ({
        ...prev,
        [slot.slot]: {
          list,
          nextBatch: novelNextBatch(Number(resp.batch ?? batch), resp),
          batch: Number(resp.batch ?? batch),
          loading: false,
          error: '',
        },
      }));
    } catch (e) {
      const msg = novelNameErrorText(e);
      setSlotCand(prev => ({ ...prev, [slot.slot]: { ...cur, loading: false, error: msg } }));
      push('error', '候选获取失败', msg);
    }
  };

  const doSelect = async (slot: NovelNameSlot, rawName: string): Promise<'ok' | 'pending' | 'error'> => {
    if (!data || novelSlotSelectDisabled(data, slot)) return 'error';
    const name = String(rawName ?? '').trim();
    if (!name) {
      setRowError(prev => ({ ...prev, [slot.slot]: '请输入名字' }));
      return 'error';
    }
    const hadName = !!String(slot.name ?? '').trim();
    setBusySlot(prev => ({ ...prev, [slot.slot]: true }));
    setRowError(prev => ({ ...prev, [slot.slot]: '' }));
    setActionError('');
    try {
      const resp = await api.novelNameSelect(jobId, slot.slot, name);
      if (novelSelectNeedsConfirm(resp, hadName)) {
        setRename({
          slot: slot.slot, name, label: slot.label || slot.slot,
          view: novelRenameConfirmView(resp, slot.label),
        });
        return 'pending';
      }
      const notice = novelRenameNotice(resp, slot.label);
      if (notice) push('success', '改名已生效', notice.replace(/^改名已生效：/, ''));
      else push('success', '已选定名字', `${slot.label || slot.slot} → ${name}`);
      await reload();
      onChanged?.();
      return 'ok';
    } catch (e) {
      const msg = novelNameErrorText(e);
      setRowError(prev => ({ ...prev, [slot.slot]: msg }));
      push('error', '选名失败', msg);
      return 'error';
    } finally {
      setBusySlot(prev => ({ ...prev, [slot.slot]: false }));
    }
  };

  const doLock = async (slot: NovelNameSlot, locked: boolean) => {
    if (!data || novelSlotLockActionDisabled(data, slot)) return;
    setBusySlot(prev => ({ ...prev, [slot.slot]: true }));
    setRowError(prev => ({ ...prev, [slot.slot]: '' }));
    try {
      await api.novelNameLock(jobId, slot.slot, locked);
      push('success', locked ? '已锁定' : '已解锁', slot.label || slot.slot);
      await reload();
      onChanged?.();
    } catch (e) {
      const msg = novelNameErrorText(e);
      setRowError(prev => ({ ...prev, [slot.slot]: msg }));
      push('error', locked ? '锁定失败' : '解锁失败', msg);
    } finally {
      setBusySlot(prev => ({ ...prev, [slot.slot]: false }));
    }
  };

  const submitHand = async (slot: NovelNameSlot) => {
    const r = await doSelect(slot, handValue[slot.slot] || '');
    if (r === 'ok') {
      setHandValue(prev => ({ ...prev, [slot.slot]: '' }));
      setHandOpen(prev => ({ ...prev, [slot.slot]: false }));
    }
  };

  const onRenameConfirmed = async (slot: string) => {
    setHandValue(prev => ({ ...prev, [slot]: '' }));
    setHandOpen(prev => ({ ...prev, [slot]: false }));
    await reload();
    onChanged?.();
  };

  const doSkip = async (skipped: boolean) => {
    if (skipBusy) return;
    if (skipped && typeof window !== 'undefined' && !window.confirm(
      '跳过后后续设定/大纲/正文由模型自行起名，导出不受占位符限制；已有台账名字保留。确定跳过？',
    )) return;
    setSkipBusy(true);
    setActionError('');
    try {
      await api.novelNameSkip(jobId, skipped);
      await reload();
      onChanged?.();
      push('success', skipped ? '已跳过着名' : '已取消跳过', skipped ? '后续由模型自行起名' : '已补齐缺失槽位的推荐名');
    } catch (e) {
      const msg = novelNameErrorText(e);
      setActionError(msg);
      push('error', skipped ? '跳过失败' : '取消跳过失败', msg);
    } finally {
      setSkipBusy(false);
    }
  };

  /** 只在点击后逐个调用 select 采用首个候选；挂载/刷新不会自动写 */
  const adoptRecommended = async () => {
    if (adoptBusy || !data) return;
    const targets = novelAdoptTargets(data);
    if (!targets.length) return;
    setAdoptBusy(true);
    setActionError('');
    let okCount = 0;
    const failures: string[] = [];
    for (let i = 0; i < targets.length; i++) {
      const t = targets[i];
      setAdoptProgress(`${i + 1}/${targets.length}`);
      try {
        const resp = await api.novelNameSelect(jobId, t.slot, t.name);
        if (!novelSelectConfirmedOk(resp)) {
          failures.push(`${t.label}：后端未确认生效`);
          continue;
        }
        okCount++;
      } catch (e) {
        failures.push(`${t.label}：${novelNameErrorText(e)}`);
      }
    }
    setAdoptProgress('');
    setAdoptBusy(false);
    await reload();
    onChanged?.();
    if (okCount) push('success', '已采用推荐名', `成功 ${okCount} 个${failures.length ? `，失败 ${failures.length} 个` : ''}`);
    if (failures.length) setActionError(`部分槽位采用失败：${failures.join('；')}`);
  };

  /* ---------------- 加载 / 错误 / 空态 ---------------- */
  if (loading && !data) {
    return (
      <div className="glass-panel p-5 space-y-3" data-novel-names-loading>
        <div className="skeleton h-6 w-40" />
        <div className="skeleton h-20 w-full" />
        <div className="skeleton h-20 w-full" />
      </div>
    );
  }
  if (error && !data) {
    return (
      <div className="glass-panel p-8 text-center" data-novel-names-error>
        <div className="text-[13px] text-ink-700">起名状态读取失败</div>
        <div className="text-[12px] text-ink-500 mt-1 break-words">{error}</div>
        <button type="button" className="btn-ghost mt-3" onClick={() => { void reload(); }}>重试</button>
      </div>
    );
  }
  if (!data) {
    return (
      <div className="glass-panel p-8 text-center" data-novel-names-empty>
        <div className="text-[12.5px] text-ink-500">暂无起名数据</div>
        <button type="button" className="btn-ghost mt-3" onClick={() => { void reload(); }}>重新读取</button>
      </div>
    );
  }

  if (!data.has_slots) {
    return (
      <div className="space-y-3" data-novel-names-no-slots>
        <div className="glass-panel p-4 sm:p-5 space-y-2">
          <div className="text-[12.5px] font-semibold text-white">起名</div>
          <div className="rounded-lg px-3 py-2.5 text-[12px] leading-6" style={infoStyle()}>
            该任务未带起名槽位（旧灵感/旧任务），沿用原有流程
          </div>
        </div>
      </div>
    );
  }

  const skipped = data.skipped || data.names_skipped;

  return (
    <div className="space-y-4 min-w-0" data-novel-names-tab>
      <div className="glass-panel p-4 sm:p-5 space-y-3">
        <div className="flex items-start justify-between gap-3 flex-wrap">
          <div className="min-w-0">
            <div className="text-[12.5px] font-semibold text-white">起名</div>
            <div className="text-[11.5px] text-ink-500 mt-1 leading-5">
              为任务里的专名槽位选定名字；未命名的槽位在书名、一句话卖点、角色与大纲中显示为占位标签。
              改名不会自动替换已写正文；「重新起名」会先预览所有未锁定槽位的新名，确认后才生效（锁定槽位不动）。
            </div>
          </div>
          <div className="flex items-center gap-1.5 shrink-0 flex-wrap">
            <button type="button" className="btn-ghost !py-1 !px-2.5 text-[11.5px]"
              disabled={loading || skipBusy || adoptBusy}
              onClick={() => { void reload(); }}>{loading ? '刷新中…' : '刷新'}</button>
            {onRunStage && (
              <button type="button" className="btn-ghost !py-1 !px-2.5 text-[11.5px]"
                data-run-names-stage
                disabled={stageBusy || skipBusy || adoptBusy || stageAction === 'none'}
                title={stageAction === 'none'
                  ? (!data.naming_enabled ? '起名生成已关闭' : '该任务没有可补齐或可重抽的槽位')
                  : skipped ? '已跳过着名：重新起名会恢复使用新名字'
                    : stageAction === 'reroll' ? '重新抽取未锁定槽位：先预览旧名→新名，确认后才生效'
                      : stageBusy ? '任务正在运行中' : '补齐缺失槽位的推荐名（后端现有起名阶段接口）'}
                onClick={onRunStage}>
                {stageRunning && currentStage === 'names' ? '起名阶段运行中…' : stageLabel}
              </button>
            )}
          </div>
        </div>

        {error && (
          <div className="rounded-lg px-3 py-2 text-[11.5px] flex items-center gap-2 flex-wrap" style={errorStyle()}>
            <span className="flex-1 min-w-0 break-words">刷新失败：{error}</span>
            <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]" onClick={() => { void reload(); }}>重试</button>
          </div>
        )}

        {skipped && (
          <div className="rounded-lg px-3 py-2.5 text-[12px] leading-6 flex items-center gap-2 flex-wrap" style={warnStyle()} data-novel-names-skipped>
            <span className="flex-1 min-w-0">已跳过着名：后续设定/大纲/正文由模型自行起名，导出不受占位符限制</span>
            <button type="button" className="btn-ghost !py-1 !px-2.5 text-[11px] shrink-0"
              disabled={skipBusy || adoptBusy}
              onClick={() => { void doSkip(false); }}>{skipBusy ? '处理中…' : '取消跳过'}</button>
          </div>
        )}

        {!data.naming_enabled && (
          <div className="rounded-lg px-3 py-2.5 text-[12px] leading-6" style={warnStyle()} data-novel-names-disabled>
            <div className="font-medium">起名生成已关闭</div>
            <div className="text-[11.5px] mt-0.5">已有台账名字仍会显示并用于导出；生成候选、换批与选名已禁用。</div>
          </div>
        )}

        {actionError && (
          <div className="rounded-lg px-3 py-2 text-[11.5px] break-words" style={errorStyle()}>{actionError}</div>
        )}

        <div className="flex items-center gap-2 flex-wrap text-[11.5px] text-ink-500" data-novel-names-summary>
          <span>槽位 {slots.length}</span>
          <span>· 已命名 {namedCount}</span>
          <span>· 未命名 {unresolved.length}</span>
          {unresolved.length > 0 && (
            <span className="chip-soft chip !py-0.5" data-novel-names-unresolved>还有 {unresolved.length} 个未命名</span>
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
        {unsupported.length > 0 && (
          <div className="text-[11px] leading-5" data-novel-names-unsupported>
            <span className="chip !py-0.5" style={warnStyle()}>
              不支持多名字槽位（count&gt;1）：{unsupported.length} 个，已跳过
            </span>
          </div>
        )}
      </div>

      {slots.length === 0 ? (
        <div className="glass-panel p-8 text-center text-[12.5px] text-ink-500" data-novel-names-empty-slots>
          任务没有可用的起名槽位
        </div>
      ) : groups.map(group => (
        <div key={group.kind || 'other'} className="space-y-2.5" data-novel-name-group={group.kind || 'other'}>
          <div className="flex items-center gap-2 flex-wrap">
            <div className="text-[12px] font-semibold text-white">{group.label}</div>
            <span className="chip-soft chip !py-0.5">{group.slots.length}</span>
          </div>
          {group.slots.map(slot => {
            const cand = overrideFor(slot);
            const currentName = String(slot.name ?? '').trim();
            const selectDisabled = novelSlotSelectDisabled(data, slot);
            const genDisabled = novelSlotGenerateDisabled(data, slot);
            const lockDisabled = novelSlotLockActionDisabled(data, slot);
            const busy = !!busySlot[slot.slot];
            const rowMsg = rowError[slot.slot] || '';
            const countUnsupported = slot.count_supported === false;
            return (
              <div key={slot.slot} className="glass-panel p-3.5 space-y-2.5 min-w-0" data-novel-name-slot={slot.slot}>
                <div className="flex items-start justify-between gap-2 flex-wrap">
                  <div className="flex items-center gap-1.5 flex-wrap min-w-0">
                    <span className="text-[12.5px] font-medium text-white break-words">{slot.label || slot.slot}</span>
                    <span className="chip-soft chip !py-0.5">{slot.slot}</span>
                    <span className="chip-soft chip !py-0.5">{kindLabelOf(slot)}</span>
                    {slot.locked && (
                      <span className="chip !py-0.5" style={warnStyle()} data-novel-name-locked>已锁定</span>
                    )}
                  </div>
                  <div className="flex items-center gap-1.5 shrink-0">
                    {currentName ? (
                      <span className="chip !py-0.5 text-white" data-novel-current-name
                        style={{ background: 'rgb(var(--brand-600))', border: '1px solid rgb(var(--brand-700))' }}>
                        当前：{currentName}
                      </span>
                    ) : (
                      <span className="chip !py-0.5" data-novel-current-name="none"
                        style={{ background: 'rgba(var(--status-muted-bg),0.10)', border: '1px dashed rgb(var(--ink-400))', color: 'rgb(var(--ink-600))' }}>
                        待命名
                      </span>
                    )}
                  </div>
                </div>

                {countUnsupported && (
                  <div className="rounded-lg px-2.5 py-2 text-[11px] leading-5" style={warnStyle()} data-novel-count-unsupported>
                    {slot.warning || `该槽位 count=${slot.count ?? '?'}，暂不支持多名字`}
                  </div>
                )}

                {!countUnsupported && (
                  <>
                    {slot.locked && (
                      <div className="text-[11px] text-ink-500">已锁定：先解锁再更换名字。</div>
                    )}
                    {rowMsg && (
                      <div className="rounded-lg px-2.5 py-2 text-[11px] leading-5 break-words" style={errorStyle()} data-novel-slot-error={slot.slot}>
                        {rowMsg}
                      </div>
                    )}
                    {cand.error && (
                      <div className="rounded-lg px-2.5 py-2 text-[11px] leading-5 flex items-center gap-2 flex-wrap" style={errorStyle()} data-novel-candidates-error={slot.slot}>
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
                              data-novel-candidate-name={cname}>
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
                                  data-novel-select-candidate={cname}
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

                    {cand.loading && <div className="text-[11px] text-ink-500">正在获取候选…</div>}

                    <div className="flex items-center gap-1.5 flex-wrap">
                      <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]"
                        data-novel-change-batch={slot.slot}
                        disabled={genDisabled || busy || cand.loading}
                        title={slot.locked ? '已锁定，先解锁再更换名字'
                          : !data.naming_enabled ? '起名生成已关闭'
                            : skipped ? '已跳过着名' : undefined}
                        onClick={() => { void loadBatch(slot); }}>{cand.loading ? '获取中…' : '换一批'}</button>
                      <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]"
                        data-novel-handfill-toggle={slot.slot}
                        disabled={selectDisabled || busy}
                        onClick={() => setHandOpen(prev => ({ ...prev, [slot.slot]: !prev[slot.slot] }))}>
                        {handOpen[slot.slot] ? '收起手填' : '手填'}
                      </button>
                      <span className="flex-1" />
                      <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]"
                        data-novel-lock-toggle={slot.slot}
                        disabled={lockDisabled || busy}
                        title={lockDisabled ? '先选定名字再锁定' : (slot.locked ? '解锁后允许更换名字' : '锁定后不允许改名')}
                        onClick={() => { void doLock(slot, !slot.locked); }}>
                        {busy ? '处理中…' : slot.locked ? '解锁' : '锁定'}
                      </button>
                    </div>

                    {handOpen[slot.slot] && (
                      <div className="flex items-center gap-1.5 flex-wrap" data-novel-handfill-row={slot.slot}>
                        <input className="input-base !py-1.5 !px-2.5 text-[12px] flex-1 min-w-[140px]"
                          data-novel-handfill-input={slot.slot}
                          placeholder="输入新名字"
                          value={handValue[slot.slot] || ''}
                          maxLength={64}
                          disabled={selectDisabled || busy}
                          onChange={e => setHandValue(prev => ({ ...prev, [slot.slot]: e.target.value }))}
                          onKeyDown={e => {
                            if (e.key === 'Enter') { e.preventDefault(); void submitHand(slot); }
                          }} />
                        <button type="button" className="btn-primary !py-1 !px-2.5 text-[11px]"
                          data-novel-handfill-submit={slot.slot}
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
        <NovelRenameDialog
          jobId={jobId}
          rename={rename}
          onClose={() => setRename(null)}
          onConfirmed={onRenameConfirmed}
          push={push}
        />
      )}
    </div>
  );
}
