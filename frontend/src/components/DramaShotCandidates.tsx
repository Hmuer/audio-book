'use client';

import { useCallback, useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import { api } from '@/lib/api';
import { formatDateTime } from '@/lib/time';
import {
  defaultCandidateId, parseBlockedReason, parseCandidates, retryProgress,
  type ShotCandidate, type ShotCandidatesView,
} from '@/lib/drama';

/* ============================================================
   出图候选挑选 + blocked 人工放行（P5 前端）
   - 候选按 attempt 升序，标 attempt 序号与生成时间；点选 → select
   - 默认选中最新成功版，可改选
   - blocked 显示原因码文案；单镜 / 整集人工放行（放行前二次确认）
   - 重试进度：单镜 已用/上限、整集 已用/上限
   ============================================================ */

interface Props {
  shotId: number;
  shotIdx: number;
  /** 本集所有 blocked 镜 id（整集放行用；后端暂无整集端点，逐镜放行） */
  episodeBlockedShotIds?: number[];
  onClose: () => void;
  /** 选中候选 / 放行成功后回调（父组件刷新该镜或整集） */
  onChanged?: (what: 'select' | 'unblock' | 'unblock_episode') => void;
  push: (kind: 'success' | 'error' | 'info', title: string, detail?: string) => void;
}

export default function DramaShotCandidates({
  shotId, shotIdx, episodeBlockedShotIds = [], onClose, onChanged, push,
}: Props) {
  const [view, setView] = useState<ShotCandidatesView | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [picked, setPicked] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);
  const [confirm, setConfirm] = useState<null | { scope: 'shot' | 'episode'; count: number }>(null);
  const [reason, setReason] = useState('');

  const load = useCallback(async () => {
    setLoading(true); setError('');
    try {
      const raw = await api.dramaShotCandidates(shotId);
      const v = parseCandidates(raw);
      setView(v);
      setPicked(defaultCandidateId(v.items));
    } catch (e: any) {
      setError(String(e?.message || '读取候选失败'));
    } finally {
      setLoading(false);
    }
  }, [shotId]);

  useEffect(() => { void load(); }, [load]);

  const select = async (c: ShotCandidate) => {
    if (busy) return;
    setBusy(true);
    try {
      await api.dramaSelectCandidate(shotId, c.id);
      push('success', `已选定第 ${c.attempt} 次候选`, '该镜状态与图已更新');
      onChanged?.('select');
      await load();
    } catch (e: any) {
      push('error', '选定失败', String(e?.message || ''));
    } finally {
      setBusy(false);
    }
  };

  const unblock = async (scope: 'shot' | 'episode') => {
    if (busy) return;
    setBusy(true);
    try {
      if (scope === 'shot') {
        await api.dramaUnblockShot(shotId, reason.trim());
        push('success', '已人工放行该镜', '已置 pending，不重置重试计数');
      } else {
        // 后端暂无整集放行端点：逐镜放行，失败的镜汇总提示
        let ok = 0; const failed: number[] = [];
        for (const id of episodeBlockedShotIds) {
          try { await api.dramaUnblockShot(id, reason.trim()); ok += 1; }
          catch { failed.push(id); }
        }
        push(failed.length ? 'info' : 'success', `整集放行完成：成功 ${ok} 镜`,
          failed.length ? `失败 ${failed.length} 镜（可能已不是 blocked）` : '已置 pending，不重置重试计数');
      }
      setConfirm(null); setReason('');
      onChanged?.(scope === 'shot' ? 'unblock' : 'unblock_episode');
      await load();
    } catch (e: any) {
      push('error', '放行失败', String(e?.message || ''));
    } finally {
      setBusy(false);
    }
  };

  const blocked = parseBlockedReason(view?.error);
  const shotProgress = retryProgress(view?.imageAttempt, view?.perShotLimit);
  const epProgress = retryProgress(view?.episodeRetryCount, view?.perEpisodeLimit);

  return createPortal(
    <div className="fixed inset-0 z-[70] flex items-center justify-center p-4"
      style={{ background: 'rgba(var(--color-black),0.6)' }}
      role="dialog" aria-modal="true" aria-label={`第 ${shotIdx} 镜候选与放行`}
      onClick={onClose}>
      <div className="glass-panel w-full max-w-[860px] max-h-[88vh] flex flex-col overflow-hidden"
        onClick={e => e.stopPropagation()}>
        <div className="px-4 py-3 border-b border-ink-300/70 space-y-1.5">
          <div className="flex items-center gap-2 flex-wrap">
            <div className="text-[13px] font-semibold text-white">第 {shotIdx} 镜 · 出图候选与放行</div>
            <span className="flex-1" />
            <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]" onClick={() => void load()}>刷新</button>
            <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]" onClick={onClose}>关闭</button>
          </div>
          {/* 重试进度：单镜 / 整集 */}
          <div className="flex items-center gap-3 flex-wrap text-[11px] text-ink-500">
            <span>
              本镜重试：<span className="tabular-nums" style={{ color: shotProgress.over ? 'rgb(var(--status-warn-fg))' : undefined }}>{shotProgress.text}</span>
              {shotProgress.known ? '' : '（上限未知）'}
            </span>
            <span>
              本集已用：<span className="tabular-nums" style={{ color: epProgress.over ? 'rgb(var(--status-warn-fg))' : undefined }}>{epProgress.text}</span>
              {epProgress.known ? '' : '（上限未知）'}
            </span>
            {view?.multiCharacter && <span>多人同框（上限按多人计）</span>}
            <span>状态：{view?.imageStatus || '—'}</span>
          </div>
          {blocked && (
            <div className="text-[11.5px]" style={{ color: 'rgb(var(--status-error-fg))' }}>
              已拦截 · {blocked.label}
              {blocked.detail ? `：${blocked.detail}` : ''}
            </div>
          )}
        </div>

        <div className="flex-1 overflow-auto p-4 space-y-3">
          {loading && <div className="text-[12px] text-ink-500 py-10 text-center">读取候选…</div>}
          {!loading && error && (
            <div className="text-[12px] py-10 text-center" style={{ color: 'rgb(var(--status-error-fg))' }}>
              {error}
              <div className="mt-2">
                <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]" onClick={() => void load()}>重试</button>
              </div>
            </div>
          )}
          {!loading && !error && view && view.items.length === 0 && (
            <div className="text-[12px] text-ink-500 py-10 text-center">该镜还没有候选图</div>
          )}

          {!loading && !error && view && view.items.length > 0 && (
            <div className="grid grid-cols-2 sm:grid-cols-3 gap-3">
              {view.items.map(c => {
                const isPicked = picked === c.id;
                const isSelected = c.status === 'selected';
                return (
                  <div key={c.id} className="surface !p-2 space-y-1.5" style={{ borderRadius: 'var(--radius-sm)' }}>
                    <button type="button"
                      className="w-full aspect-[9/16] overflow-hidden block p-0 border-0 text-left focus-ring"
                      style={{ borderRadius: 'var(--radius-xs)', cursor: 'pointer' }}
                      disabled={busy}
                      aria-pressed={isPicked}
                      aria-label={`选择第 ${c.attempt} 次候选`}
                      onClick={() => setPicked(c.id)}>
                      {c.previewUrl
                        ? <img src={c.previewUrl} alt={`第 ${c.attempt} 次候选`} className="w-full h-full object-cover" />
                        : (
                          <div className="w-full h-full grid place-items-center text-center px-2"
                            style={{ background: 'rgb(var(--ink-200))' }}>
                            <span className="text-[10.5px] text-ink-500">
                              候选图不可预览<br />（接口未提供按候选取图）
                            </span>
                          </div>
                        )}
                    </button>
                    <div className="flex items-center gap-1.5 text-[11px]">
                      <span className="text-white tabular-nums">#{c.attempt}</span>
                      <span className="text-ink-500">{c.createdAt ? formatDateTime(c.createdAt) : '—'}</span>
                      <span className="flex-1" />
                      {isSelected && <span className="text-[10.5px]" style={{ color: 'rgb(var(--status-success-fg))' }}>当前使用</span>}
                    </div>
                    <div className="text-[10.5px] text-ink-500">
                      质检：{c.qaStatus || '未知'}
                      {c.issues.length > 0 && ` · ${c.issues.join('；')}`}
                    </div>
                    <button type="button" className="btn-ghost w-full !py-1 !px-2 text-[11px]"
                      disabled={busy || !c.hasFile}
                      title={c.hasFile ? undefined : '该候选没有可用文件（后端会 422）'}
                      onClick={() => void select(c)}>
                      {isSelected ? '已选定' : `选定第 ${c.attempt} 次`}
                    </button>
                  </div>
                );
              })}
            </div>
          )}
        </div>

        {/* 底部：放行入口 */}
        <div className="px-4 py-3 border-t border-ink-300/70 flex items-center gap-2 flex-wrap">
          <span className="text-[11px] text-ink-500">
            放行只把 blocked 置回 pending，不重置重试计数；重新生成仍会计费，且可能出废片。
          </span>
          <span className="flex-1" />
          <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]"
            disabled={busy || episodeBlockedShotIds.length === 0}
            onClick={() => setConfirm({ scope: 'episode', count: episodeBlockedShotIds.length })}>
            整集人工放行（{episodeBlockedShotIds.length} 镜）
          </button>
          <button type="button" className="btn-primary !py-1 !px-3 text-[11px]"
            disabled={busy || view?.imageStatus !== 'blocked'}
            title={view?.imageStatus !== 'blocked' ? '只有 blocked 的镜头可以放行' : undefined}
            onClick={() => setConfirm({ scope: 'shot', count: 1 })}>
            人工放行此镜
          </button>
        </div>
      </div>

      {/* 二次确认 */}
      {confirm && (
        <div className="fixed inset-0 z-[80] flex items-center justify-center p-4"
          style={{ background: 'rgba(var(--color-black),0.66)' }}
          role="dialog" aria-modal="true" aria-label="确认人工放行"
          onClick={() => setConfirm(null)}>
          <div className="glass-panel w-full max-w-[480px] p-4 space-y-3" onClick={e => e.stopPropagation()}>
            <div className="text-[13px] font-semibold text-white">
              {confirm.scope === 'shot' ? `确认放行第 ${shotIdx} 镜？` : `确认放行本集 ${confirm.count} 个 blocked 镜？`}
            </div>
            <div className="text-[12px] text-ink-600">
              放行后该镜回到 pending，不会自动重新生成；你手动重新生成时仍会计费，且可能出废片。
              重试计数不重置（单镜 {shotProgress.text}、本集 {epProgress.text}）。
              {confirm.scope === 'episode' && ' 后端暂无整集放行端点，这里会逐镜放行。'}
            </div>
            <input className="input text-[12px]" placeholder="放行原因（可选）"
              value={reason} maxLength={512} onChange={e => setReason(e.target.value)} />
            <div className="flex items-center gap-2 justify-end">
              <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]" onClick={() => setConfirm(null)}>取消</button>
              <button type="button" className="btn-primary !py-1 !px-3 text-[11px]" disabled={busy}
                onClick={() => void unblock(confirm.scope)}>
                {busy ? '处理中…' : '确认放行'}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>,
    document.body,
  );
}
