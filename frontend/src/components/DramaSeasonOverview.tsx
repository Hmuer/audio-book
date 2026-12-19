'use client';

import { Fragment, useMemo } from 'react';
import type { DramaEpisodeBrief } from '@/lib/api';
import {
  UNKNOWN_LABEL, overviewFailureText, overviewRow, toneChipStyle,
  type OverviewRow,
} from '@/lib/drama';

/* ============================================================
   P0 · 全季总览（只读矩阵，契约 §4）
   每集一行：文本状态 / 媒体状态 / 当前阶段 / 失败原因 / 停在第几集 / 游标位置。
   首屏常驻「当前卷 / 集 / 阶段」游标 + 失败定位 + 文本/媒体双轨。
   字段缺失（老数据 / ctx 缺失时后端返回 null）一律显示 unknown，不用旧字段臆测。
   只读：无任何写操作入口。
   ============================================================ */

function trackTone(state: string): Parameters<typeof toneChipStyle>[0] {
  if (!state || state === UNKNOWN_LABEL) return 'muted';
  if (state === 'ready' || state === 'composed') return 'ok';
  if (state === 'failed' || state === 'blocked' || state === 'degraded') return 'bad';
  if (state === 'paused' || state === 'partial') return 'warn';
  if (state === 'queued' || state === 'running' || state.endsWith('_running')) return 'synth';
  return 'cold';
}

function StateCell({ raw, label }: { raw: string; label: string }) {
  const tone = trackTone(raw);
  const st = toneChipStyle(tone);
  const unknown = !raw;
  return (
    // 显式高度：.chip 是 inline-flex，在 table-cell 里按基线对齐会被撑到 ~51px，行高就守不住 47px
    <span className="chip !py-0 !px-1.5 text-[10.5px] !h-[18px] !leading-[18px] align-middle"
      style={{ background: st.background, color: st.color }}
      title={unknown ? '后端未返回该字段' : raw}>
      <span className="badge-dot" style={{ backgroundColor: st.color }} />
      {label}
    </span>
  );
}

export default function DramaSeasonOverview({ episodes }: { episodes: DramaEpisodeBrief[] }) {
  const rows = useMemo<OverviewRow[]>(() => (episodes || []).map(e => overviewRow(e as any)), [episodes]);

  /** episode_id → 第 N 集（停在第几集 / 游标位置都用它解析，不显示主键） */
  const numberById = useMemo(() => {
    const m = new Map<string, number>();
    for (const r of rows) if (r.id) m.set(r.id, r.episodeNumber);
    return m;
  }, [rows]);
  const epLabel = (id: string) => {
    if (!id) return '—';
    const n = numberById.get(id);
    return n ? `第 ${n} 集` : id; // 解析不到才退回主键
  };

  /** 游标条：取第一条有游标的集 */
  const cursorRow = useMemo(() => rows.find(r => r.cursor), [rows]);
  // W353：失败集优先按集自身 status=failed 判定；failure 只在任务级失败时才有
  const failed = useMemo(() => rows.filter(r => r.failed || r.failure), [rows]);
  const pending = useMemo(() => rows.filter(r => r.pendingContract).length, [rows]);

  if (rows.length === 0) {
    return (
      <div className="glass-panel py-12 text-center">
        <div className="text-[13px] text-ink-500">还没有集数据</div>
      </div>
    );
  }

  return (
    <div className="space-y-3">
      {/* 首屏常驻：当前卷 / 集 / 阶段 游标 + 失败定位 + 双轨计数 */}
      <div className="glass-panel p-4 space-y-2.5">
        <div className="flex items-center gap-2 flex-wrap">
          <div className="text-[12.5px] font-semibold text-white">全季总览</div>
          <span className="chip-soft chip !py-0.5">{rows.length} 集</span>
          <span className="flex-1" />
          <span className="text-[10.5px] text-ink-500">只读</span>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
          {[
            { k: '当前卷', v: cursorRow?.cursor?.volumeIndex ? `第 ${cursorRow.cursor.volumeIndex} 卷` : UNKNOWN_LABEL },
            { k: '当前集', v: cursorRow?.cursor?.episodeId ? epLabel(cursorRow.cursor.episodeId) : UNKNOWN_LABEL },
            { k: '当前阶段', v: cursorRow?.cursor?.phase ? (overviewRow({ current_stage: cursorRow.cursor.phase }).stageLabel) : UNKNOWN_LABEL },
          ].map(it => (
            <div key={it.k} className="surface !p-2.5" style={{ borderRadius: 'var(--radius-sm)' }}>
              <div className="text-[10.5px] text-ink-500">{it.k}</div>
              <div className="text-[12.5px] text-white mt-0.5 break-words">{it.v}</div>
            </div>
          ))}
        </div>

        {/* 文本 / 媒体双轨 */}
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
          <div className="surface !p-2.5" style={{ borderRadius: 'var(--radius-sm)' }}>
            <div className="text-[10.5px] text-ink-500 mb-1">文本轨</div>
            <div className="flex items-center gap-1.5 flex-wrap text-[11px] text-ink-600">
              <span>就绪 {rows.filter(r => r.textState === 'ready').length}</span>
              <span>·</span>
              <span>进行中 {rows.filter(r => ['queued', 'running'].includes(r.textState)).length}</span>
              <span>·</span>
              <span>失败/降级/暂停 {rows.filter(r => ['failed', 'degraded', 'paused'].includes(r.textState)).length}</span>
            </div>
          </div>
          <div className="surface !p-2.5" style={{ borderRadius: 'var(--radius-sm)' }}>
            <div className="text-[10.5px] text-ink-500 mb-1">媒体轨</div>
            <div className="flex items-center gap-1.5 flex-wrap text-[11px] text-ink-600">
              <span>已合成 {rows.filter(r => r.mediaState === 'composed').length}</span>
              <span>·</span>
              <span>进行中 {rows.filter(r => r.mediaState.endsWith('_running')).length}</span>
              <span>·</span>
              <span>失败/拦截 {rows.filter(r => ['failed', 'blocked'].includes(r.mediaState)).length}</span>
            </div>
          </div>
        </div>

        {/* 失败定位 */}
        <div className="text-[11px] text-ink-600">
          {failed.length === 0
            ? <span className="text-ink-500">暂无失败定位</span>
            : <span style={{ color: 'rgb(var(--status-error-fg))' }}>
                失败 {failed.length} 集：{failed.slice(0, 3).map(r => `第 ${r.episodeNumber} 集`).join('、')}
                {failed.length > 3 ? ' …' : ''}
              </span>}
        </div>

        {pending > 0 && (
          <div className="text-[10.5px] text-ink-500">
            {pending} 集的 text_state / media_state 后端未返回，显示为 unknown。
          </div>
        )}
      </div>

      {/* 矩阵：每集一行 */}
      <div className="glass-panel !p-0 overflow-hidden">
        <div className="overflow-x-auto">
          <table className="w-full text-[12px]">
            <thead>
              <tr className="text-left text-ink-500 border-b border-ink-300/70">
                <th className="px-3 py-2 font-medium w-24 whitespace-nowrap">集</th>
                <th className="px-3 py-2 font-medium whitespace-nowrap">标题</th>
                <th className="px-3 py-2 font-medium w-28 whitespace-nowrap">文本状态</th>
                <th className="px-3 py-2 font-medium w-32 whitespace-nowrap">媒体状态</th>
                <th className="px-3 py-2 font-medium w-28 whitespace-nowrap">当前阶段</th>
                <th className="px-3 py-2 font-medium whitespace-nowrap"
                  title="失败集显示原因；其它集显示自己的进度">失败原因 / 状态</th>
                <th className="px-3 py-2 font-medium w-28 whitespace-nowrap hidden lg:table-cell">停在第几集</th>
                <th className="px-3 py-2 font-medium w-44 whitespace-nowrap hidden 2xl:table-cell">游标位置</th>
              </tr>
            </thead>
            <tbody>
              {rows.map(r => {
                // W360：复用详情页的人话解析；原文只进 tooltip，不铺进单元格
                const failureView = overviewFailureText(r.failure);
                const cursorText = r.cursor
                  ? [
                      r.cursor.phase ? overviewRow({ current_stage: r.cursor.phase }).stageLabel : '',
                      r.cursor.volumeIndex ? `第 ${r.cursor.volumeIndex} 卷` : '',
                      r.cursor.episodeId ? epLabel(r.cursor.episodeId) : '',
                    ].filter(Boolean).join(' · ')
                  : UNKNOWN_LABEL;
                return (
                  <Fragment key={r.id || r.idx}>
                  <tr className="border-b border-ink-300/40" style={{ height: 47 }}>
                    <td className="px-3 py-2 text-ink-500 tabular-nums whitespace-nowrap">
                      <span className="inline-flex items-center gap-1.5">
                        {/* W353：失败集必须有明确状态点，不能只在失败原因列里找 */}
                        {r.failed && (
                          <span className="badge-dot shrink-0" data-episode-failed-dot
                            style={{ background: 'rgb(var(--status-error-fg))' }}
                            title="本集状态：已失败" />
                        )}
                        第 {r.episodeNumber} 集
                      </span>
                    </td>
                    <td className="px-3 py-2 text-ink-700 max-w-[240px] truncate" title={r.title}>{r.title || '—'}</td>
                    <td className="px-3 py-2"><StateCell raw={r.textState} label={r.textLabel} /></td>
                    <td className="px-3 py-2"><StateCell raw={r.mediaState} label={r.mediaLabel} /></td>
                    <td className="px-3 py-2 text-ink-600">{r.stageLabel}</td>
                    <td className="px-3 py-2 min-w-0">
                      {r.failed ? (
                        <span className="inline-flex items-center gap-1.5" data-episode-failed
                          style={{ color: 'rgb(var(--status-error-fg))' }}>
                          <span className="badge-dot shrink-0" style={{ background: 'rgb(var(--status-error-fg))' }} />
                          已失败
                        </span>
                      ) : r.progressLabel ? (
                        <span className="text-ink-500" title="该集自身的状态">{r.progressLabel}</span>
                      ) : (
                        <span className="text-ink-500">—</span>
                      )}
                    </td>
                    <td className="px-3 py-2 text-ink-600 hidden lg:table-cell">
                      {r.stalledAtEpisodeId ? epLabel(r.stalledAtEpisodeId) : '—'}
                    </td>
                    <td className="px-3 py-2 text-ink-600 hidden 2xl:table-cell truncate" title={cursorText}>{cursorText}</td>
                  </tr>
                  {/* W360：失败原因整行宽显示（1440 下失败列只有 ~107px，塞不下整句）。
                      状态在上一行；原文只在 title，不铺进单元格。 */}
                  {failureView && (
                    <tr className="border-b border-ink-300/40" data-overview-failure-row>
                      <td colSpan={8} className="px-3 pb-2 pt-0">
                        <div className="text-[11.5px] leading-5 break-words pl-[21px]"
                          style={{ color: 'rgb(var(--status-error-fg))' }}>
                          <span className="font-medium">失败原因：</span>
                          <span data-overview-failure title={failureView.raw}>{failureView.text}</span>
                        </div>
                      </td>
                    </tr>
                  )}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}
