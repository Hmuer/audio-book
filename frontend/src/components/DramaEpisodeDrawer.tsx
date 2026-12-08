'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { api, type DramaEpisodeBrief, type DramaVolume } from '@/lib/api';
import {
  EPISODE_FILTERS, buildWorkbenchHash, episodeProgressMeta, matchEpisodeFilter, toneChipStyle,
  type EpisodeFilterKey,
} from '@/lib/drama';

/* ============================================================
   集数触发器 + 按卷分组抽屉（阶段 1 · 千集导航）
   - 触发器：显示「第 N 卷 · 第 M 集」，点开抽屉
   - 抽屉：卷分组 + 虚拟滚动（只渲染可视区行）+ 集号搜索 + 状态过滤
   - 跳到第 N 集：输入集号直接定位（跨卷）
   废弃原「横向铺全部集号」胶囊条
   ============================================================ */

const ROW_H = 44;        // 每行高度（px），虚拟滚动按固定行高计算
const VIEW_H = 420;      // 列表可视高度
const PAGE = 50;         // 每次分页拉取条数（契约 limit 上限 200）

export type EpisodeDrawerProps = {
  dramaId: string;
  /** 当前定位：卷号 + 集号 */
  currentVol?: number;
  currentEp?: number;
  /** 选中某集：回传卷号与集号，由父级切集并写回 URL */
  onSelect: (pos: { vol: number; ep: number; epId: string }) => void;
};

type Row =
  | { kind: 'volume'; vol: DramaVolume; key: string }
  | { kind: 'episode'; ep: DramaEpisodeBrief; volSeq: number; key: string };

export default function EpisodeDrawer({ dramaId, currentVol, currentEp, onSelect }: EpisodeDrawerProps) {
  const [open, setOpen] = useState(false);
  const [volumes, setVolumes] = useState<DramaVolume[]>([]);
  const [volLoading, setVolLoading] = useState(false);
  const [volError, setVolError] = useState('');
  // 每卷已加载的集（懒加载：展开某卷才拉）
  const [byVol, setByVol] = useState<Record<number, { items: DramaEpisodeBrief[]; total: number; loading: boolean; error: string }>>({});
  const [expanded, setExpanded] = useState<Record<number, boolean>>({});
  const [filter, setFilter] = useState<EpisodeFilterKey>('all');
  const [q, setQ] = useState('');
  const [jump, setJump] = useState('');
  const [jumpErr, setJumpErr] = useState('');
  const [scrollTop, setScrollTop] = useState(0);
  const listRef = useRef<HTMLDivElement | null>(null);

  const loadVolumes = useCallback(async () => {
    setVolLoading(true); setVolError('');
    try {
      const d = await api.dramaVolumes(dramaId);
      const items = d.items || [];
      setVolumes(items);
      // 默认展开当前所在卷；没有定位时展开第一卷
      const want = currentVol ?? items[0]?.seq;
      if (want != null) setExpanded({ [want]: true });
    } catch (e: any) {
      setVolError(String(e?.detail || e?.message || '分卷加载失败'));
    } finally { setVolLoading(false); }
  }, [dramaId, currentVol]);

  const loadVolEpisodes = useCallback(async (seq: number) => {
    setByVol(prev => ({ ...prev, [seq]: { items: prev[seq]?.items || [], total: prev[seq]?.total || 0, loading: true, error: '' } }));
    try {
      const d = await api.dramaEpisodes(dramaId, { volume_seq: seq, offset: 0, limit: 200 });
      setByVol(prev => ({ ...prev, [seq]: { items: d.items || [], total: Number(d.total ?? 0), loading: false, error: '' } }));
    } catch (e: any) {
      setByVol(prev => ({ ...prev, [seq]: { ...(prev[seq] || { items: [], total: 0 }), loading: false, error: String(e?.detail || e?.message || '集列表加载失败') } }));
    }
  }, [dramaId]);

  // 打开时拉卷；已展开的卷拉集
  useEffect(() => {
    if (!open) return;
    loadVolumes();
  }, [open, loadVolumes]);

  useEffect(() => {
    if (!open) return;
    Object.entries(expanded).forEach(([seq, on]) => {
      const n = Number(seq);
      if (on && !byVol[n]) loadVolEpisodes(n);
    });
  }, [open, expanded, byVol, loadVolEpisodes]);

  // 关闭：Esc
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setOpen(false); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open]);

  /** 搜索：只匹配集号（数字）或标题 */
  const matchQ = useCallback((ep: DramaEpisodeBrief) => {
    const t = q.trim();
    if (!t) return true;
    if (/^\d+$/.test(t)) return String(ep.idx) === t || String(ep.idx).startsWith(t);
    return String(ep.title || '').toLowerCase().includes(t.toLowerCase());
  }, [q]);

  /** 展平为虚拟滚动的行序列：卷标题行 + 该卷（展开且过滤后）的集行 */
  const rows: Row[] = useMemo(() => {
    const out: Row[] = [];
    for (const v of volumes) {
      out.push({ kind: 'volume', vol: v, key: `v-${v.seq}` });
      if (!expanded[v.seq]) continue;
      const st = byVol[v.seq];
      const list = (st?.items || []).filter(ep => matchEpisodeFilter(ep, filter) && matchQ(ep));
      for (const ep of list) out.push({ kind: 'episode', ep, volSeq: v.seq, key: `e-${ep.id}` });
    }
    return out;
  }, [volumes, expanded, byVol, filter, matchQ]);

  // 虚拟滚动：只渲染可视窗口内的行
  const totalH = rows.length * ROW_H;
  const start = Math.max(0, Math.floor(scrollTop / ROW_H) - 4);
  const end = Math.min(rows.length, Math.ceil((scrollTop + VIEW_H) / ROW_H) + 4);
  const visible = rows.slice(start, end);

  /** 跳到第 N 集：按集号定位所在卷（卷内集号连续，用各卷 episode_count 累加推算） */
  const doJump = async () => {
    setJumpErr('');
    const n = Number(jump.trim());
    if (!Number.isFinite(n) || n < 1) { setJumpErr('请输入大于 0 的集号'); return; }
    // 先在已加载的卷里找
    for (const [seqStr, st] of Object.entries(byVol)) {
      const hit = (st.items || []).find(e => e.idx === n);
      if (hit) { onSelect({ vol: Number(seqStr), ep: n, epId: hit.id }); setOpen(false); return; }
    }
    // 否则按卷累加推算所在卷，再拉该卷
    let acc = 0;
    let target: DramaVolume | null = null;
    for (const v of volumes) {
      if (n <= acc + (v.episode_count || 0)) { target = v; break; }
      acc += v.episode_count || 0;
    }
    if (!target) { setJumpErr(`没有第 ${n} 集（当前共 ${volumes.reduce((s, v) => s + (v.episode_count || 0), 0)} 集）`); return; }
    setExpanded(prev => ({ ...prev, [target!.seq]: true }));
    try {
      const d = await api.dramaEpisodes(dramaId, { volume_seq: target.seq, offset: 0, limit: 200 });
      const hit = (d.items || []).find(e => e.idx === n);
      if (!hit) { setJumpErr(`第 ${target.seq} 卷里没有第 ${n} 集`); return; }
      setByVol(prev => ({ ...prev, [target!.seq]: { items: d.items || [], total: Number(d.total ?? 0), loading: false, error: '' } }));
      onSelect({ vol: target.seq, ep: n, epId: hit.id });
      setOpen(false);
    } catch (e: any) {
      setJumpErr(String(e?.detail || e?.message || '跳转失败'));
    }
  };

  const triggerLabel = currentEp
    ? `第 ${currentVol ?? '—'} 卷 · 第 ${currentEp} 集`
    : '选择集';

  return (
    <>
      <button type="button" className="btn-ghost !py-1.5 !px-3 text-[12px]"
        onClick={() => setOpen(true)} aria-haspopup="dialog" aria-expanded={open}
        title="按卷选择集">
        <span className="tabular-nums">{triggerLabel}</span>
        <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2"
          strokeLinecap="round" strokeLinejoin="round"><polyline points="6 9 12 15 18 9" /></svg>
      </button>

      {open && typeof document !== 'undefined' && createPortal(
        <div className="fixed inset-0 z-[75] grid place-items-center p-3 sm:p-6"
          style={{ background: 'rgba(0,0,0,0.72)' }}
          onMouseDown={() => setOpen(false)}
          role="dialog" aria-modal="true" aria-label="选择集">
          <div className="bg-ink-100 border border-ink-300 w-full max-w-[560px] max-h-[90vh] overflow-hidden flex flex-col animate-scale-in"
            style={{ borderRadius: 'var(--radius-md)' }}
            onMouseDown={e => e.stopPropagation()}>
            {/* 标题栏 */}
            <div className="shrink-0 px-4 py-3 flex items-center justify-between gap-2"
              style={{ borderBottom: '1px solid rgb(var(--ink-300))', background: 'rgb(var(--ink-50))' }}>
              <div className="text-[14px] font-semibold text-white">选择集</div>
              <button type="button" onClick={() => setOpen(false)} aria-label="关闭"
                className="w-7 h-7 grid place-items-center text-ink-600 hover:text-ink-900 hover:bg-ink-200"
                style={{ borderRadius: 'var(--radius-xs)' }}>
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><line x1="18" y1="6" x2="6" y2="18" /><line x1="6" y1="6" x2="18" y2="18" /></svg>
              </button>
            </div>

            {/* 搜索 / 过滤 / 跳转 */}
            <div className="shrink-0 px-4 py-2.5 space-y-2" style={{ borderBottom: '1px solid rgb(var(--ink-300))' }}>
              <div className="flex items-center gap-2 flex-wrap">
                <input className="input !py-1.5 text-[12px] flex-1 min-w-[140px]" placeholder="搜索集号或标题"
                  value={q} onChange={e => setQ(e.target.value)} aria-label="搜索集号或标题" />
                <div className="flex items-center gap-1">
                  <input className="input !py-1.5 text-[12px] w-24" placeholder="第 N 集" inputMode="numeric"
                    value={jump} onChange={e => setJump(e.target.value.replace(/[^\d]/g, ''))}
                    onKeyDown={e => { if (e.key === 'Enter') doJump(); }} aria-label="跳到第 N 集" />
                  <button type="button" className="btn-ghost !py-1.5 !px-2.5 text-[11.5px]" onClick={doJump}>跳转</button>
                </div>
              </div>
              <div className="flex items-center gap-1.5 flex-wrap">
                {EPISODE_FILTERS.map(f => {
                  const active = filter === f.key;
                  return (
                    <button key={f.key} type="button" onClick={() => setFilter(f.key)}
                      className="px-2.5 py-1 text-[11.5px] transition-all"
                      style={{
                        borderRadius: 'var(--radius-sm)',
                        background: active ? 'rgba(var(--brand-600),0.9)' : 'rgb(var(--ink-200))',
                        color: active ? 'rgb(var(--color-white))' : 'rgb(var(--ink-700))',
                        border: `1px solid ${active ? 'rgba(var(--brand-400),0.7)' : 'rgb(var(--ink-300))'}`,
                      }}>{f.label}</button>
                  );
                })}
              </div>
              {jumpErr && <div className="text-[11px]" style={{ color: 'rgb(var(--status-error-fg))' }}>{jumpErr}</div>}
            </div>

            {/* 卷分组 + 虚拟滚动列表 */}
            <div ref={listRef} className="flex-1 min-h-0 overflow-y-auto"
              style={{ height: VIEW_H }}
              onScroll={e => setScrollTop((e.target as HTMLDivElement).scrollTop)}>
              {volLoading && volumes.length === 0 ? (
                <div className="p-4 space-y-2">{[1, 2, 3].map(i => <div key={i} className="skeleton h-9 w-full" />)}</div>
              ) : volError ? (
                <div className="p-6 text-center">
                  <div className="text-[12.5px] text-ink-700">分卷加载失败</div>
                  <div className="text-[11px] text-ink-500 mt-1 break-words">{volError}</div>
                  <button className="btn-ghost mt-2 !py-1 !px-2.5 text-[11.5px]" onClick={loadVolumes}>重试</button>
                </div>
              ) : volumes.length === 0 ? (
                <div className="p-8 text-center text-[12px] text-ink-500">还没有分卷数据</div>
              ) : (
                <div style={{ height: totalH, position: 'relative' }}>
                  {visible.map((r, i) => {
                    const top = (start + i) * ROW_H;
                    if (r.kind === 'volume') {
                      const v = r.vol;
                      const on = !!expanded[v.seq];
                      return (
                        <button key={r.key} type="button"
                          onClick={() => setExpanded(prev => ({ ...prev, [v.seq]: !prev[v.seq] }))}
                          className="absolute inset-x-0 px-3 flex items-center gap-2 text-left hover:bg-ink-200/60"
                          style={{ top, height: ROW_H, borderBottom: '1px solid rgba(var(--ink-300),0.5)' }}
                          aria-expanded={on}>
                          <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2"
                            strokeLinecap="round" strokeLinejoin="round"
                            className={`shrink-0 transition-transform ${on ? 'rotate-90' : ''}`}
                            style={{ color: 'rgb(var(--ink-500))' }}><polyline points="9 18 15 12 9 6" /></svg>
                          <span className="text-[12.5px] font-medium text-white truncate">{v.title || `第 ${v.seq} 卷`}</span>
                          <span className="text-[10.5px] text-ink-500 tabular-nums shrink-0">{v.episode_count} 集</span>
                          <span className="text-[10.5px] text-ink-500 tabular-nums shrink-0 ml-auto">
                            出本 {v.text_ready_count} · 成片 {v.media_ready_count}
                          </span>
                        </button>
                      );
                    }
                    const ep = r.ep;
                    const meta = episodeProgressMeta(ep);
                    const st = toneChipStyle(meta.tone);
                    const active = currentEp === ep.idx && (currentVol ?? r.volSeq) === r.volSeq;
                    return (
                      <button key={r.key} type="button"
                        onClick={() => { onSelect({ vol: r.volSeq, ep: ep.idx, epId: ep.id }); setOpen(false); }}
                        className="absolute inset-x-0 pl-8 pr-3 flex items-center gap-2 text-left hover:bg-ink-200/40"
                        style={{
                          top, height: ROW_H,
                          borderBottom: '1px solid rgba(var(--ink-300),0.3)',
                          background: active ? 'rgba(var(--brand-600),0.12)' : undefined,
                        }}>
                        <span className="text-[11px] text-ink-500 tabular-nums w-10 shrink-0">#{ep.idx}</span>
                        <span className="text-[12.5px] text-ink-700 truncate flex-1 min-w-0">{ep.title || `第 ${ep.idx} 集`}</span>
                        <span className="chip !py-0.5 shrink-0" style={{ background: st.background, color: st.color }}>
                          <span className="badge-dot" style={{ backgroundColor: st.color }} />{meta.label}
                        </span>
                      </button>
                    );
                  })}
                  {rows.length === 0 && (
                    <div className="p-8 text-center text-[12px] text-ink-500">没有符合条件的集</div>
                  )}
                </div>
              )}
            </div>

            {/* 底部说明 */}
            <div className="shrink-0 px-4 py-2.5 flex items-center justify-between gap-2"
              style={{ borderTop: '1px solid rgb(var(--ink-300))', background: 'rgb(var(--ink-50))' }}>
              <span className="text-[10.5px] text-ink-500">
                共 {volumes.reduce((s, v) => s + (v.episode_count || 0), 0)} 集 · 先选卷再选集
              </span>
              <button type="button" className="btn-ghost !py-1 !px-2.5 text-[11.5px]" onClick={() => setOpen(false)}>关闭</button>
            </div>
          </div>
        </div>,
        document.body
      )}
    </>
  );
}

/** 供父级写回地址栏（切集后同步 URL，刷新可回位） */
export function workbenchHashFor(dramaId: string, vol?: number, ep?: number, stage?: string): string {
  return buildWorkbenchHash(dramaId, vol && ep ? { vol, ep, stage } : undefined);
}
