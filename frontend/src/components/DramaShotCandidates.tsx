'use client';

import { useCallback, useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import { api } from '@/lib/api';
import { formatDateTime } from '@/lib/time';
import {
  defaultCandidateId, parseBlockedReason, parseCandidates, retryProgress,
  type ShotCandidate, type ShotCandidatesView,
} from '@/lib/drama';
import type { AuthRequest } from '@/lib/dramaAuth';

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
  /** W322：放行是「绕过质检闸门」，共用页面上的授权弹窗（action=qa_unblock） */
  askAuth: (req: AuthRequest) => void;
  push: (kind: 'success' | 'error' | 'info', title: string, detail?: string) => void;
}

export default function DramaShotCandidates({
  shotId, shotIdx, episodeBlockedShotIds = [], onClose, onChanged, askAuth, push,
}: Props) {
  const [view, setView] = useState<ShotCandidatesView | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [picked, setPicked] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);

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

  /** 真正执行放行：payload 由共享授权弹窗给（reason_code + reason_text） */
  const runUnblock = async (scope: 'shot' | 'episode',
    payload: { reason_code: string; reason_text: string }) => {
    setBusy(true);
    try {
      if (scope === 'shot') {
        const r = await api.dramaUnblockShot(shotId, payload);
        push('success', '已人工放行该镜', '已置 pending，不重置重试计数');
        onChanged?.('unblock');
        await load();
        return r;
      }
      // 后端暂无整集放行端点：逐镜放行（每次都是一条授权记录），失败镜汇总提示
      let ok = 0; const failed: number[] = []; let last: any = null;
      for (const id of episodeBlockedShotIds) {
        try {
          last = await api.dramaUnblockShot(id, payload);
          ok += 1;
        } catch { failed.push(id); }
      }
      push(failed.length ? 'info' : 'success', `整集放行完成：成功 ${ok} 镜`,
        failed.length ? `失败 ${failed.length} 镜（可能已不是 blocked）` : '已置 pending，不重置重试计数');
      onChanged?.('unblock_episode');
      await load();
      if (failed.length) throw new Error(`失败 ${failed.length} 镜`);
      return last;
    } finally {
      setBusy(false);
    }
  };

  const askUnblock = (scope: 'shot' | 'episode') => {
    const count = scope === 'shot' ? 1 : episodeBlockedShotIds.length;
    askAuth({
      action: 'qa_unblock',
      title: scope === 'shot' ? `人工放行第 ${shotIdx} 镜？` : `整集人工放行 ${count} 个 blocked 镜？`,
      target: scope === 'shot' ? `第 ${shotIdx} 镜（1 镜）` : `本集 ${count} 个 blocked 镜`,
      consequence: '放行只把 blocked 置回 pending，不会自动重新生成；重试计数不重置。'
        + '之后手动重新生成仍会计费，且可能出废片。'
        + (scope === 'episode' ? ' 后端暂无整集放行端点，这里会逐镜放行（每镜一条授权记录）。' : ''),
      confirmText: '放行',
      run: payload => runUnblock(scope, payload),
    });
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
            onClick={() => askUnblock('episode')}>
            整集人工放行（{episodeBlockedShotIds.length} 镜）
          </button>
          <button type="button" className="btn-primary !py-1 !px-3 text-[11px]"
            disabled={busy || view?.imageStatus !== 'blocked'}
            title={view?.imageStatus !== 'blocked' ? '只有 blocked 的镜头可以放行' : undefined}
            onClick={() => askUnblock('shot')}>
            人工放行此镜
          </button>
        </div>
      </div>

    </div>,
    document.body,
  );
}
