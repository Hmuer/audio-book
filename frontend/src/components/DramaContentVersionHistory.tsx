'use client';

import { useCallback, useEffect, useState } from 'react';
import { api, ContentApiError } from '@/lib/api';
import { formatDateTime } from '@/lib/time';
import {
  parseVersionList, planSaveRetry, sourceLabelOf, toneChipStyle,
  type ContentVersionItem,
} from '@/lib/drama';

/* ============================================================
   内容版本历史（契约 §B.1 / §B.4）
   - 版本列表（不含正文，含 hash/source/note/locked/created_at）
   - 查看某一版正文（GET …/versions/{version}）
   - 回滚到某版本（POST …/rollback，生成新版本，不删历史）
   只读 + 回滚；不删除任何版本。
   ============================================================ */

interface Props {
  targetType: string;
  targetId: string;
  /** 当前版本号：回滚时作为 expected_version */
  currentVersion: number | null;
  onClose: () => void;
  /** 回滚成功后回调（父组件刷新当前内容） */
  onRolledBack?: (resp: any) => void;
  push: (kind: 'success' | 'error' | 'info', title: string, detail?: string) => void;
}

export default function DramaContentVersionHistory({
  targetType, targetId, currentVersion, onClose, onRolledBack, push,
}: Props) {
  const [items, setItems] = useState<ContentVersionItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [viewing, setViewing] = useState<{ version: number; content: any } | null>(null);
  const [viewBusy, setViewBusy] = useState(false);
  const [rollbackBusy, setRollbackBusy] = useState<number | null>(null);
  const [confirmVersion, setConfirmVersion] = useState<number | null>(null);
  const [note, setNote] = useState('');

  const load = useCallback(async () => {
    setLoading(true); setError('');
    try {
      const raw = await api.dramaContentVersions(targetType, targetId, 1, 20);
      setItems(parseVersionList(raw).items);
    } catch (e: any) {
      setError(String(e?.message || '读取版本历史失败'));
    } finally {
      setLoading(false);
    }
  }, [targetType, targetId]);

  useEffect(() => { void load(); }, [load]);

  const view = async (v: number) => {
    setViewBusy(true);
    try {
      const raw = await api.dramaContentVersion(targetType, targetId, v);
      setViewing({ version: v, content: (raw as any)?.content ?? raw });
    } catch (e: any) {
      push('error', '读取该版本失败', String(e?.message || ''));
    } finally {
      setViewBusy(false);
    }
  };

  const rollback = async (v: number) => {
    if (currentVersion == null) {
      push('error', '无法回滚', '当前版本号未知，请刷新后重试');
      return;
    }
    setRollbackBusy(v);
    try {
      const resp: any = await api.dramaContentRollback(targetType, targetId, {
        to_version: v, expected_version: currentVersion,
        edit_note: note.trim() || `回到第 ${v} 版`,
      });
      push('success', `已回滚到第 ${v} 版`, `生成新版本 v${resp?.version ?? '?'}，历史版本保留`);
      setConfirmVersion(null); setNote('');
      onRolledBack?.(resp);
      onClose();
    } catch (e: any) {
      if (e instanceof ContentApiError) {
        const plan = planSaveRetry(e.body);
        if (plan.action === 'locked') {
          push('error', 'AI 已锁定，需人工解锁', '该内容已被锁定，请先解锁再回滚');
        } else if (plan.action === 'conflict') {
          push('error', '回滚冲突', '内容已被其他修改更新，请刷新后重试');
        } else if (plan.action === 'need_version') {
          push('error', '回滚失败', '缺少版本号，请刷新后重试');
        } else {
          push('error', '回滚失败', plan.action === 'none' ? plan.message : String(e?.message || ''));
        }
      } else {
        push('error', '回滚失败', String(e?.message || ''));
      }
    } finally {
      setRollbackBusy(null);
    }
  };

  return (
    <div className="fixed inset-0 z-[70] flex items-center justify-center p-4"
      style={{ background: 'rgba(var(--color-black),0.6)' }}
      role="dialog" aria-modal="true" aria-label="版本历史"
      onClick={onClose}>
      <div className="glass-panel w-full max-w-[820px] max-h-[86vh] flex flex-col overflow-hidden"
        onClick={e => e.stopPropagation()}>
        <div className="flex items-center gap-2 px-4 py-3 border-b border-ink-300/70">
          <div className="text-[13px] font-semibold text-white">版本历史</div>
          <span className="text-[11px] text-ink-500">{targetType} · {targetId}</span>
          <span className="flex-1" />
          <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]" onClick={onClose}>关闭</button>
        </div>

        <div className="flex-1 overflow-auto p-4 space-y-3">
          {loading && <div className="text-[12px] text-ink-500 py-8 text-center">读取版本历史…</div>}
          {!loading && error && (
            <div className="text-[12px] py-8 text-center" style={{ color: 'rgb(var(--status-error-fg))' }}>
              {error}
              <div className="mt-2">
                <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]" onClick={() => void load()}>重试</button>
              </div>
            </div>
          )}
          {!loading && !error && items.length === 0 && (
            <div className="text-[12px] text-ink-500 py-8 text-center">还没有版本记录</div>
          )}

          {!loading && !error && items.length > 0 && (
            <table className="w-full text-[12px]">
              <thead>
                <tr className="text-left text-ink-500 border-b border-ink-300/70">
                  <th className="py-2 pr-3 font-medium w-14 whitespace-nowrap">版本</th>
                  <th className="py-2 pr-3 font-medium w-16 whitespace-nowrap">来源</th>
                  <th className="py-2 pr-3 font-medium">备注</th>
                  <th className="py-2 pr-3 font-medium w-36 whitespace-nowrap">时间</th>
                  <th className="py-2 pr-3 font-medium w-16 whitespace-nowrap">锁定</th>
                  <th className="py-2 font-medium w-32 whitespace-nowrap text-right">操作</th>
                </tr>
              </thead>
              <tbody>
                {[...items].sort((a, b) => b.version - a.version).map(it => {
                  const src = sourceLabelOf(it.source);
                  const st = toneChipStyle(src.tone);
                  const isCurrent = currentVersion != null && it.version === currentVersion;
                  return (
                    <tr key={it.version} className="border-b border-ink-300/40" style={{ height: 44 }}>
                      <td className="py-2 pr-3 tabular-nums text-ink-700">
                        v{it.version}
                        {isCurrent && <span className="ml-1 text-[10.5px] text-ink-500">当前</span>}
                      </td>
                      <td className="py-2 pr-3">
                        <span className="chip !py-0 !px-1.5 text-[10.5px] !h-[18px] !leading-[18px] align-middle"
                          style={{ background: st.background, color: st.color }}>
                          <span className="badge-dot" style={{ backgroundColor: st.color }} />
                          {src.label}
                        </span>
                      </td>
                      <td className="py-2 pr-3 text-ink-600 max-w-[220px] truncate" title={it.editNote}>
                        {it.editNote || '—'}
                      </td>
                      <td className="py-2 pr-3 text-ink-500 tabular-nums whitespace-nowrap">
                        {it.createdAt ? formatDateTime(it.createdAt) : '—'}
                      </td>
                      <td className="py-2 pr-3 text-ink-500">{it.locked ? '已锁' : '—'}</td>
                      <td className="py-2 text-right whitespace-nowrap">
                        <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]"
                          disabled={viewBusy} onClick={() => void view(it.version)}>查看</button>
                        <button type="button" className="btn-ghost !py-1 !px-2 text-[11px] ml-1"
                          disabled={isCurrent || rollbackBusy != null}
                          title={isCurrent ? '已是当前版本' : '回滚会生成新版本，历史保留'}
                          onClick={() => { setConfirmVersion(it.version); setNote(''); }}>回滚</button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}

          {/* 某一版正文 */}
          {viewing && (
            <div className="surface !p-3 space-y-2" style={{ borderRadius: 'var(--radius-sm)' }}>
              <div className="flex items-center gap-2">
                <div className="text-[12px] font-medium text-white">v{viewing.version} 正文</div>
                <span className="flex-1" />
                <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]" onClick={() => setViewing(null)}>收起</button>
              </div>
              <pre className="text-[11px] text-ink-600 whitespace-pre-wrap break-words max-h-[260px] overflow-auto">
                {typeof viewing.content === 'string'
                  ? viewing.content
                  : JSON.stringify(viewing.content, null, 2)}
              </pre>
            </div>
          )}

          {/* 回滚确认 */}
          {confirmVersion != null && (
            <div className="surface !p-3 space-y-2" style={{ borderRadius: 'var(--radius-sm)' }}>
              <div className="text-[12px] text-white">回滚到 v{confirmVersion}？</div>
              <div className="text-[11px] text-ink-500">
                会生成一个新版本（来源记为「回滚」），v{confirmVersion} 之后的历史版本保留不删；回滚同样会触发下游失效，需要你再决定重跑范围。
              </div>
              <input className="input text-[12px]" placeholder="备注（可选，显示在版本历史）"
                value={note} maxLength={512} onChange={e => setNote(e.target.value)} />
              <div className="flex items-center gap-2 justify-end">
                <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]"
                  onClick={() => setConfirmVersion(null)}>取消</button>
                <button type="button" className="btn-primary !py-1 !px-3 text-[11px]"
                  disabled={rollbackBusy != null}
                  onClick={() => void rollback(confirmVersion)}>
                  {rollbackBusy != null ? '回滚中…' : `确认回滚到 v${confirmVersion}`}
                </button>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
