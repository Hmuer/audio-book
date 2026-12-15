'use client';

import { useCallback, useEffect, useState } from 'react';
import { api, type DramaVolume } from '@/lib/api';
import { toneChipStyle } from '@/lib/drama';
import DramaInlineContent from '@/components/DramaInlineContent';

/* ============================================================
   分卷大纲面板（全局工作区 · 阶段 1）
   数据：GET /api/drama/projects/{id}/volumes
   每卷：标题 / 摘要 / 集数 / 出本进度 / 成片进度
   ============================================================ */

function Bar({ percent }: { percent: number }) {
  return (
    <div className="progress-track">
      <div className="progress-fill" style={{ width: `${Math.max(0, Math.min(100, percent))}%` }} />
    </div>
  );
}

export default function DramaVolumesPanel({ dramaId, push, onContentSaved }: {
  dramaId: string;
  push?: (kind: 'success' | 'error' | 'info', title: string, detail?: string) => void;
  onContentSaved?: (resp: any) => void;
}) {
  const [items, setItems] = useState<DramaVolume[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');

  const load = useCallback(async () => {
    setLoading(true); setError('');
    try {
      const d = await api.dramaVolumes(dramaId);
      setItems(d.items || []);
    } catch (e: any) {
      setError(String(e?.detail || e?.message || '分卷加载失败'));
    } finally { setLoading(false); }
  }, [dramaId]);

  useEffect(() => { load(); }, [load]);

  if (loading && items.length === 0) {
    return (
      <div className="glass-panel p-5 space-y-3">
        {[1, 2, 3].map(i => <div key={i} className="skeleton h-14 w-full" />)}
      </div>
    );
  }
  if (error) {
    return (
      <div className="glass-panel p-8 text-center">
        <div className="text-[13px] text-ink-700">分卷大纲加载失败</div>
        <div className="text-[12px] text-ink-500 mt-1 break-words">{error}</div>
        <button className="btn-ghost mt-3" onClick={load}>重试</button>
      </div>
    );
  }
  if (items.length === 0) {
    return (
      <div className="glass-panel py-12 text-center">
        <div className="text-[13px] text-ink-500">还没有分卷大纲</div>
        <div className="text-[11.5px] text-ink-500 mt-1">生成大纲与设定后，分卷会按集数自动划分</div>
      </div>
    );
  }

  return (
    <div className="space-y-3">
      <div className="glass-panel px-4 py-3 flex items-center justify-between gap-2 flex-wrap">
        <div className="text-[12.5px] font-semibold text-white">分卷大纲</div>
        <div className="flex items-center gap-3 text-[11px] text-ink-500 tabular-nums">
          <span>共 {items.length} 卷</span>
          <span>{items.reduce((s, v) => s + (v.episode_count || 0), 0)} 集</span>
          <button className="btn-ghost !py-0.5 !px-2 text-[10.5px]" onClick={load}>刷新</button>
        </div>
      </div>

      {items.map(v => {
        const total = v.episode_count || 0;
        const textPct = total ? Math.round((v.text_ready_count || 0) * 100 / total) : 0;
        const mediaPct = total ? Math.round((v.media_ready_count || 0) * 100 / total) : 0;
        const ready = v.status === 'ready';
        const st = toneChipStyle(ready ? 'ok' : 'muted');
        return (
          <div key={v.seq} className="glass-panel p-4 space-y-2.5">
            <div className="flex items-center gap-2 flex-wrap min-w-0">
              <span className="text-[11px] text-ink-500 tabular-nums shrink-0">第 {v.seq} 卷</span>
              <span className="text-[13px] font-medium text-white truncate">{v.title || `第 ${v.seq} 卷`}</span>
              <span className="chip !py-0.5" style={{ background: st.background, color: st.color }}>
                <span className="badge-dot" style={{ backgroundColor: st.color }} />
                {ready ? '已就绪' : '进行中'}
              </span>
              <span className="text-[11px] text-ink-500 tabular-nums ml-auto shrink-0">{total} 集</span>
            </div>

            {push && (
              <div className="pt-1">
                {/* 卷列表没有主键 id：优先用 id，缺失时用卷序号当 target_id，并带 volume_seq */}
                <DramaInlineContent
                  targetType="volume_outline"
                  targetId={(v as any).id ?? v.seq}
                  label={`第 ${v.seq} 卷 · 卷纲`}
                  extraPatch={{ volume_seq: Number(v.seq) }}
                  push={push} onSaved={onContentSaved} />
              </div>
            )}

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <div className="flex items-center justify-between text-[11px] mb-1">
                  <span className="text-ink-500">已出本</span>
                  <span className="text-ink-600 tabular-nums">{v.text_ready_count || 0} / {total}</span>
                </div>
                <Bar percent={textPct} />
              </div>
              <div>
                <div className="flex items-center justify-between text-[11px] mb-1">
                  <span className="text-ink-500">已成片</span>
                  <span className="text-ink-600 tabular-nums">{v.media_ready_count || 0} / {total}</span>
                </div>
                <Bar percent={mediaPct} />
              </div>
            </div>
          </div>
        );
      })}
    </div>
  );
}
