'use client';

import { useCallback, useEffect, useMemo, useState, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { api, errToLog } from '@/lib/api';
import { formatDateTime } from '@/lib/time';
import {
  API_NOT_READY_HINT, API_NOT_READY_TITLE, APPROX_BADGE_TEXT, DATA_UNAVAILABLE_TEXT, DEMAND_DISCLAIMER,
  ENTRIES_LIMIT, ENTRIES_MISSING_TEXT, ENTRIES_EMPTY_TEXT, NOT_AVAILABLE_DASH, SAMPLE_ACCUMULATING_TEXT,
  cellEvidence, cellIdOf, cellState, formStats, groupByL1, heatLevelOf, heatMetricOf, heatStyleOf,
  insufficientStyle, isApiReady, isApprox, itemHeatText, legendOf, metricText, numberText, orderedForms, sourceLabels,
  sufficiencyView, unavailableItems, windowText,
  type CellEvidence, type DemandCell, type DemandForm, type DemandMapResp, type HeatMetricKey,
} from '@/lib/demandMap';

/* ============================================================
   需求地图 · 候选空槽（W303）
   口径：docs/research/demand-map-20261217/mvp.md
   三条硬纪律见 lib/demandMap.ts 顶部注释（null ≠ 0 / 不可得不估算 / 近似要标记）
   ============================================================ */

const DAY_OPTIONS = [1, 7, 30] as const;

function errMsg(e: unknown): string {
  return String((errToLog(e) as any)?.message || e || '未知错误').replace(/^HTTP \d+:\s*/, '');
}
function statusOf(e: unknown): number {
  return Number((e as any)?.status) || 0;
}

/** 小问号 tooltip（内容取契约 legend；hover / 键盘聚焦展开） */
function Tip({ text, label = '查看口径' }: { text: string; label?: string }) {
  return (
    <span className="relative inline-flex group/tip align-middle shrink-0">
      <button type="button" aria-label={label}
        className="grid place-items-center rounded-full border text-[10px] font-bold leading-none transition-colors hover:opacity-80"
        style={{ width: 15, height: 15, borderColor: 'rgb(var(--ink-400))', color: 'rgb(var(--ink-600))', background: 'rgb(var(--ink-200))' }}>
        ?
      </button>
      <span role="tooltip"
        className="pointer-events-none absolute left-1/2 -translate-x-1/2 top-full z-50 mt-1.5 hidden w-[240px] group-hover/tip:block has-[:focus-visible]:block rounded-lg px-2.5 py-2 text-[11px] leading-4 whitespace-normal font-normal"
        style={{ background: 'rgb(var(--ink-100))', border: '1px solid rgb(var(--ink-300))', color: 'rgb(var(--ink-600))' }}>
        {text}
      </span>
    </span>
  );
}

/** 「近似」小标：数值旁的小标记，tooltip 走 legend */
function ApproxBadge({ text }: { text: string }) {
  return (
    <span className="relative inline-flex group/approx align-middle shrink-0">
      <span tabIndex={0}
        className="rounded px-1 py-[1px] text-[9.5px] font-medium leading-none cursor-help"
        style={{ background: 'rgba(var(--status-warn-bg),0.16)', color: 'rgb(var(--status-warn-fg))', border: '1px solid rgba(var(--status-warn-bg),0.35)' }}>
        {APPROX_BADGE_TEXT}
      </span>
      <span role="tooltip"
        className="pointer-events-none absolute right-0 top-full z-50 mt-1.5 hidden w-[240px] group-hover/approx:block has-[:focus-visible]:block rounded-lg px-2.5 py-2 text-[11px] leading-4 whitespace-normal"
        style={{ background: 'rgb(var(--ink-100))', border: '1px solid rgb(var(--ink-300))', color: 'rgb(var(--ink-600))' }}>
        {text}
      </span>
    </span>
  );
}

/* ---------------- 单个格子 ---------------- */
function CellTile({ cell, form, legend: legendProp, selected, onOpen }: {
  cell: DemandCell;
  form: DemandForm;
  /** 契约 legend：格子里的近似 tooltip 必须用它，不能走兜底（否则用户看到的口径不是后端口径） */
  legend: DemandRespLegend;
  selected: boolean;
  onOpen: () => void;
}) {
  const state = cellState(cell);
  const metric = heatMetricOf(cell);
  const level = heatLevelOf(metric);
  const approx = isApprox(cell);
  const legend = metric ? legendOf(metric.key, legendProp) : '';
  const style = state === 'data' ? heatStyleOf(level) : insufficientStyle();
  const valueText = metric ? metricText(metric.key, metric.value) : DATA_UNAVAILABLE_TEXT;
  const metricLabel = metric ? (metric.key === 'turnover_top_n' ? '换手率' : '新面孔') : '';
  return (
    <button type="button" onClick={onOpen}
      aria-haspopup="dialog"
      data-selected={selected ? '1' : '0'}
      aria-label={`${cell.genre_l1} × ${cell.genre_l2}：${metricLabel || '无可用指标'} ${valueText}，查看证据`}
      className="group relative text-left p-2 transition-all hover:brightness-110"
      style={{
        ...style,
        width: 148, minHeight: 60,
        borderRadius: 'var(--radius-sm)',
        border: selected ? '1px solid rgb(var(--brand-400))' : '1px solid rgba(var(--ink-400),0.35)',
        boxShadow: selected ? '0 0 0 2px rgba(var(--brand-500),0.35)' : 'none',
      }}>
      <div className="text-[11.5px] font-medium leading-tight truncate" title={`${cell.genre_l1} × ${cell.genre_l2}`}>
        {cell.genre_l2 || cell.genre_l1}
      </div>
      <div className="mt-1.5 flex items-center gap-1.5 flex-wrap">
        <span className="text-[14px] font-semibold tabular-nums leading-none"
          style={{ color: state === 'data' ? 'rgb(var(--ink-900))' : 'rgb(var(--ink-600))' }}>
          {valueText}
        </span>
        {metric && approx && <ApproxBadge text={legend} />}
      </div>
      {state === 'data' && metric && (
        <div className="text-[9.5px] mt-1 leading-none" style={{ color: 'rgba(var(--ink-900),0.65)' }}>{metricLabel}</div>
      )}
    </button>
  );
}

/* ---------------- 一张形式图 ---------------- */
function FormHeatmap({ form, legend, selectedId, onOpen }: {
  form: DemandForm;
  legend: DemandRespLegend;
  selectedId: string | null;
  onOpen: (form: DemandForm, cell: DemandCell) => void;
}) {
  const groups = groupByL1(form);
  const stats = formStats(form);
  const sources = sourceLabels(form.sources);
  return (
    <div className="glass-panel p-4 sm:p-5 space-y-3 animate-fade-in">
      <div className="flex items-start justify-between gap-3 flex-wrap">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <h2 className="text-[15px] font-semibold text-white">{form.label || form.form}</h2>
            <span className="chip-soft chip !py-0.5">{stats.total} 格</span>
            {stats.insufficient > 0 && (
              <span className="chip !py-0.5"
                style={{ background: 'rgba(var(--ink-500),0.16)', color: 'rgb(var(--ink-600))' }}>
                {stats.insufficient} 格数据不足
              </span>
            )}
          </div>
          {sources.length > 0 && (
            <div className="text-[11px] text-ink-500 mt-1 break-words">来源榜单：{sources.join(' · ')}</div>
          )}
        </div>
        {/* 每种形式各自的口径：形式热度不可比，不提供合并视图 */}
        <div className="text-[10.5px] text-ink-500 shrink-0">本形式独立统计，不与其它形式加总</div>
      </div>

      {groups.length === 0 ? (
        <div className="text-[12.5px] text-ink-500 py-6 text-center">该形式没有可显示的题材格子</div>
      ) : (
        <div className="space-y-2.5">
          {groups.map(g => (
            <div key={g.l1} className="flex items-start gap-3">
              <div className="w-[76px] shrink-0 pt-2 text-[11.5px] text-ink-500 text-right truncate" title={g.l1}>{g.l1}</div>
              <div className="flex-1 min-w-0 flex flex-wrap gap-2">
                {g.cells.map(c => {
                  const id = cellIdOf(form.form, c);
                  return (
                    <CellTile key={id} cell={c} form={form} legend={legend} selected={id === selectedId}
                      onOpen={() => onOpen(form, c)} />
                  );
                })}
              </div>
            </div>
          ))}
        </div>
      )}

      {/* 图例：颜色只表达上色指标的高低，不表达机会大小 */}
      <div className="flex items-center gap-3 flex-wrap text-[10.5px] text-ink-500 pt-1 border-t border-ink-300/50">
        <span className="inline-flex items-center gap-1">
          颜色低
          {[1, 2, 3, 4].map(l => (
            <span key={l} className="inline-block w-4 h-3" style={{ ...heatStyleOf(l as 1 | 2 | 3 | 4), borderRadius: 2 }} />
          ))}
          高
        </span>
        <span>颜色只表达换手率 / 新面孔的高低，不表达机会大小</span>
        <span className="inline-flex items-center gap-1.5">
          <span className="inline-block w-4 h-3" style={{ ...insufficientStyle(), borderRadius: 2, border: '1px solid rgba(var(--ink-400),0.35)' }} />
          斜纹 = 数据不足
        </span>
        <span className="inline-flex items-center gap-1">
          {legend.turnover_top_n ? <Tip text={legend.turnover_top_n} label="换手率口径" /> : null}
          换手率
        </span>
        <span className="inline-flex items-center gap-1">
          {legend.new_faces ? <Tip text={legend.new_faces} label="新面孔口径" /> : null}
          新面孔
        </span>
      </div>
    </div>
  );
}

type DemandRespLegend = { turnover_top_n?: string; new_faces?: string; [k: string]: string | undefined };

/* ---------------- 不可得四项 ---------------- */
function UnavailablePanel({ items }: { items: ReturnType<typeof unavailableItems> }) {
  return (
    <div id="demand-unavailable" className="glass-panel p-4 sm:p-5 space-y-3 animate-fade-in">
      <div className="flex items-center gap-2 flex-wrap">
        <h2 className="text-[15px] font-semibold text-white">不可得（4 项）</h2>
        <span className="text-[11px] text-ink-500">没有可信来源，一律显示「{NOT_AVAILABLE_DASH}」，不做估算</span>
      </div>
      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-2.5">
        {items.map(u => (
          <div key={u.key} className="p-3 space-y-1.5"
            style={{ background: 'rgb(var(--ink-200))', borderRadius: 'var(--radius-sm)', border: '1px solid rgb(var(--ink-300))' }}>
            <div className="flex items-center justify-between gap-2">
              <span className="text-[12px] font-medium text-ink-700">{u.label}</span>
              <span className="text-[18px] font-semibold tabular-nums leading-none text-ink-500">{NOT_AVAILABLE_DASH}</span>
            </div>
            <div className="text-[10.5px] text-ink-500 leading-4 break-words">{u.reason || '没有可信来源'}</div>
          </div>
        ))}
      </div>
    </div>
  );
}

/* ---------------- 证据抽屉 ---------------- */
function EvidenceDrawer({ evidence, windowTxt, legend, onClose }: {
  evidence: CellEvidence;
  windowTxt: string;
  legend: DemandRespLegend;
  onClose: () => void;
}) {
  const cell = evidence.cell;
  const metrics = cell.metrics || {};
  const metric = heatMetricOf(cell);
  const approx = isApprox(cell);
  const note = cell.quality?.note || '';
  const turnoverLegend = legendOf('turnover_top_n', legend);
  const newFacesLegend = legendOf('new_faces', legend);

  return createPortal(
    <div className="fixed inset-0 z-[85] flex justify-end" role="dialog" aria-modal="true" aria-label="格子证据">
      <div className="absolute inset-0" style={{ background: 'rgba(0,0,0,0.6)' }} onClick={onClose} />
      <div className="relative w-full sm:w-[600px] max-w-[96vw] h-full overflow-y-auto animate-slide-in-right"
        style={{ background: 'rgb(var(--ink-50))', borderLeft: '1px solid rgb(var(--ink-300))' }}>
        {/* 头 */}
        <div className="sticky top-0 z-10 px-5 py-3.5 flex items-start justify-between gap-3"
          style={{ background: 'rgb(var(--ink-50))', borderBottom: '1px solid rgb(var(--ink-300))' }}>
          <div className="min-w-0">
            <div className="text-[15px] font-semibold text-white break-words">
              {evidence.formLabel} · {cell.genre_l1} × {cell.genre_l2}
            </div>
            <div className="text-[11px] text-ink-500 mt-0.5">
              点击 1 次即到证据 · 此处不含估算值
            </div>
          </div>
          <button type="button" className="btn-ghost !py-1 !px-2.5 text-[12px] shrink-0" onClick={onClose}>关闭</button>
        </div>

        <div className="px-5 py-4 space-y-4">
          {/* 来源 / 日期 / 样本 */}
          <div className="space-y-1.5 text-[12px]">
            <Row label="来源榜单">{evidence.sources.length ? sourceLabels(evidence.sources).join(' · ') : DATA_UNAVAILABLE_TEXT}</Row>
            <Row label="统计窗口">{windowTxt}</Row>
            <Row label="有数据天数">{numberText(metrics.days, '天')}</Row>
            <Row label="在榜样本">{numberText(metrics.samples, '条')}</Row>
            <Row label="取样口径">该格按榜内名次取前 {numberText(metrics.top_n, '条')}</Row>
          </div>

          {/* 三个上色指标 */}
          <div className="space-y-1.5">
            <div className="flex items-center gap-1.5">
              <span className="text-[12px] font-medium text-white">指标</span>
              {approx && <span className="text-[10.5px]" style={{ color: 'rgb(var(--status-warn-fg))' }}>本格为近似值</span>}
            </div>
            <div className="space-y-1 text-[12px]">
              <Row label="换手率（近似）">
                {metricText('turnover_top_n', metrics.turnover_top_n)}
                {metrics.turnover_top_n == null && <span className="text-[10.5px] text-ink-500 ml-2">（需更多天样本）</span>}
              </Row>
              <Row label="新面孔（近似）">{metricText('new_faces', metrics.new_faces)}</Row>
              <Row label="热度中位数">{numberText(metrics.heat_median)}</Row>
              <Row label="名次波动">{numberText(metrics.rank_churn)}</Row>
            </div>
          </div>

          {/* 逐日换手率：契约外扩展，给了就画 */}
          {evidence.turnoverByDay.length > 0 && (
            <div className="space-y-1.5">
              <div className="text-[12px] font-medium text-white">逐日换手率</div>
              <div className="flex flex-wrap gap-1.5">
                {evidence.turnoverByDay.map(d => (
                  <span key={d.date} className="chip-soft chip !py-0.5 text-[10.5px] tabular-nums">
                    {d.date.slice(5)} · {metricText('turnover_top_n', d.value)}
                  </span>
                ))}
              </div>
            </div>
          )}

          {/* 条目（最多 20 条） */}
          <div className="space-y-1.5">
            <div className="flex items-center gap-2 flex-wrap">
              <span className="text-[12px] font-medium text-white">在榜条目</span>
              {evidence.items == null ? (
                <span className="text-[10.5px]" style={{ color: 'rgb(var(--status-warn-fg))' }}>{ENTRIES_MISSING_TEXT}</span>
              ) : (
                <span className="text-[10.5px] text-ink-500">
                  展示 {evidence.itemsShown.length} / 共 {evidence.items.length} 条
                  {evidence.itemsTruncated && `（最多列 ${ENTRIES_LIMIT} 条）`}
                </span>
              )}
            </div>
            {evidence.items != null && evidence.itemsShown.length === 0 && (
              <div className="text-[12px] text-ink-500 py-2">{ENTRIES_EMPTY_TEXT}</div>
            )}
            {evidence.itemsShown.length > 0 && (
              <div className="space-y-1.5">
                {evidence.itemsShown.map((e, i) => {
                  const title = String(e.title ?? e.name ?? `条目 ${i + 1}`);
                  const url = typeof e.url === 'string' && /^https?:\/\//i.test(e.url) ? e.url : '';
                  const rank = e.rank ?? e.best_rank;
                  const meta = [
                    rank == null ? `名次：${NOT_AVAILABLE_DASH}` : `第 ${rank} 名`,
                    e.platform ? String(e.platform) : '',
                    `热度 ${itemHeatText(e.heat)}`,
                    e.date ? String(e.date) : '',
                  ].filter(Boolean).join(' · ');
                  return (
                    <div key={String(e.url ?? e.title ?? i)} className="flex items-start gap-2 px-3 py-2"
                      style={{ background: 'rgb(var(--ink-200))', borderRadius: 'var(--radius-sm)', border: '1px solid rgb(var(--ink-300))' }}>
                      <span className="text-[11px] text-ink-500 tabular-nums shrink-0 w-5 pt-0.5">{i + 1}</span>
                      <div className="min-w-0 flex-1">
                        {url ? (
                          <a href={url} target="_blank" rel="noreferrer"
                            className="text-[12.5px] font-medium underline underline-offset-2 break-words"
                            style={{ color: 'rgb(var(--brand-300))' }}>{title}</a>
                        ) : (
                          <span className="text-[12.5px] font-medium text-ink-800 break-words">{title}</span>
                        )}
                        <div className="text-[10.5px] text-ink-500 mt-0.5 tabular-nums">{meta}</div>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>

          {/* 口径与缺口（口径文档 §5.3 最后一块） */}
          <div className="space-y-1 text-[11px] text-ink-500 leading-5 pt-1 border-t border-ink-300/50">
            <div className="text-[12px] font-medium text-white mb-1">口径与缺口</div>
            <div>· 换手率：{turnoverLegend}</div>
            <div>· 新面孔：{newFacesLegend}</div>
            {note && <div>· {note}</div>}
            <div>· 在榜数为去重作品数；同一作品多天只算一次。</div>
            <div>· 无播放量、无集数、无全站总量、无分账。</div>
            {approx && <div>· 本格含近似指标（见上方「近似」标记）。</div>}
          </div>
        </div>
      </div>
    </div>,
    document.body,
  );
}

function Row({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex gap-3">
      <div className="w-[96px] shrink-0 text-ink-500 text-[11.5px] pt-0.5">{label}</div>
      <div className="min-w-0 flex-1 break-words text-ink-700">{children}</div>
    </div>
  );
}

/* ---------------- 页面主体 ---------------- */
/**
 * W387：`embedded` 为 true 时作为灵感页的「需求地图」标签内嵌——隐藏自带的大标题
 * （避免与灵感页页头形成双重标题），说明文字 / 1·7·30 天 / 刷新 / 数据充分性 /
 * 口径条 / 热力格 / 不可得 / 证据抽屉全部保留；默认 false 保持独立页原样。
 */
export default function DemandMapPage({ embedded = false }: { embedded?: boolean } = {}) {
  const [days, setDays] = useState<number>(7);
  const [resp, setResp] = useState<DemandMapResp | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [notReady, setNotReady] = useState(false);
  const [picked, setPicked] = useState<{ form: DemandForm; cell: DemandCell } | null>(null);
  const [drawerReady, setDrawerReady] = useState(false);

  useEffect(() => { setDrawerReady(true); }, []);

  const load = useCallback(async () => {
    setLoading(true); setError(''); setNotReady(false);
    try {
      const d = await api.demandMap(days);
      if (!isApiReady(d)) { setResp(null); setNotReady(true); }
      else { setResp(d); }
    } catch (e) {
      // 404 / 405 = 后端没上线：降级为「接口未就绪」，不白屏、不拿本地估算顶上
      const st = statusOf(e);
      if (st === 404 || st === 405) { setResp(null); setNotReady(true); }
      else { setResp(null); setError(errMsg(e)); }
    } finally { setLoading(false); }
  }, [days]);

  useEffect(() => { load(); }, [load]);

  const forms = useMemo(() => orderedForms(resp?.forms), [resp]);
  const suff = useMemo(() => sufficiencyView(resp?.sufficiency), [resp]);
  const unavailable = useMemo(() => unavailableItems(resp?.unavailable), [resp]);
  const legend: DemandRespLegend = useMemo(() => (resp?.legend && typeof resp.legend === 'object' ? resp.legend : {}), [resp]);
  const windowTxt = useMemo(() => windowText(resp?.window), [resp]);
  const selectedId = picked ? cellIdOf(picked.form.form, picked.cell) : null;
  const evidence = useMemo(
    () => (picked ? cellEvidence(picked.form, picked.cell, resp) : null),
    [picked, resp],
  );

  // 抽屉打开时锁滚动
  useEffect(() => {
    if (!picked || typeof document === 'undefined') return;
    const prev = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    return () => { document.body.style.overflow = prev; };
  }, [picked]);

  return (
    <section className="space-y-5 pb-4">
      {/* ---------- 页头 ---------- */}
      <div className="flex items-end justify-between gap-4 flex-wrap animate-fade-in">
        <div className="min-w-0">
          {!embedded && <h1 className="headline-lg text-[22px] sm:text-[24px]">需求地图 · 候选空槽</h1>}
          <p className="text-sm text-ink-500 mt-1">
            回答一个问题：在我们能免费看到的榜单里，哪些「形式 × 题材」格子有人看、但新货少——值得先做一部试水。
          </p>
        </div>
        <div className="flex items-center gap-2 shrink-0">
          <div className="flex items-center gap-1 p-1"
            style={{ background: 'rgb(var(--ink-100))', borderRadius: 'var(--radius-sm)', border: '1px solid rgb(var(--ink-300))' }}>
            {DAY_OPTIONS.map(d => (
              <button key={d} type="button" onClick={() => setDays(d)}
                aria-pressed={days === d}
                className="px-2.5 py-1 text-[12px] transition-colors disabled:opacity-40"
                style={days === d
                  ? { background: 'rgb(var(--brand-600))', color: 'rgb(var(--color-white))', borderRadius: 'var(--radius-xs)' }
                  : { color: 'rgb(var(--ink-600))', borderRadius: 'var(--radius-xs)' }}>
                近 {d} 天
              </button>
            ))}
          </div>
          <button className="btn-ghost" onClick={load} disabled={loading}>{loading ? '加载中…' : '刷新'}</button>
        </div>
      </div>

      {/* ---------- 口径条（固定位置，最显眼） ---------- */}
      <div className="px-4 py-2.5 flex items-start gap-2.5"
        style={{ background: 'rgba(var(--status-warn-bg),0.10)', border: '1px solid rgba(var(--status-warn-bg),0.4)', borderRadius: 'var(--radius-sm)' }}>
        <span className="badge-dot shrink-0 mt-1.5" style={{ background: 'rgb(var(--status-warn-fg))' }} />
        <div className="min-w-0 text-[12px]" style={{ color: 'rgb(var(--status-warn-fg))' }}>
          {DEMAND_DISCLAIMER}
          <a href="#demand-unavailable" className="underline underline-offset-2 ml-1.5">不可得 4 项见页尾 ↓</a>
        </div>
      </div>

      {/* ---------- 数据充分性 ---------- */}
      <div className="glass-panel p-4 sm:p-5 space-y-2 animate-fade-in">
        <div className="flex items-center justify-between gap-3 flex-wrap">
          <div className="flex items-center gap-2 flex-wrap">
            <span className="text-[12.5px] font-semibold text-white">数据充分性</span>
            <span className="chip-soft chip !py-0.5 text-[11px]" style={
              suff.pending
                ? { background: 'rgba(var(--status-warn-bg),0.14)', color: 'rgb(var(--status-warn-fg))' }
                : { background: 'rgba(var(--status-success-bg),0.12)', color: 'rgb(var(--status-success-fg))' }
            }>{suff.pending ? '换手率未就绪' : '换手率可用'}</span>
            <span className="text-[11.5px] text-ink-600">{suff.text}</span>
          </div>
          <div className="text-[11px] text-ink-500 tabular-nums">
            数据更新：{(resp?.generated_at && formatDateTime(resp.generated_at)) || DATA_UNAVAILABLE_TEXT} · 窗口：{windowTxt}
          </div>
        </div>
        {suff.pending && (
          <div className="text-[12px] flex items-center gap-1.5" style={{ color: 'rgb(var(--status-warn-fg))' }}>
            <span className="badge-dot shrink-0" style={{ background: 'rgb(var(--status-warn-fg))' }} />
            {suff.hint}
          </div>
        )}
      </div>

      {/* ---------- 三张热力格 / 降级 / 错误 ---------- */}
      {loading ? (
        <div className="glass-panel p-6 space-y-3">
          {[1, 2, 3].map(i => <div key={i} className="skeleton h-24 w-full" />)}
        </div>
      ) : error ? (
        <div className="glass-panel p-8 text-center space-y-2">
          <div className="text-[14px] font-medium text-ink-700">需求地图加载失败</div>
          <div className="text-[12px] text-ink-500 break-words">{error}</div>
          <button className="btn-ghost mt-2" onClick={load}>重试</button>
        </div>
      ) : notReady ? (
        <div className="glass-panel p-8 text-center space-y-2" data-demand="not-ready">
          <div className="text-[14px] font-medium text-ink-700">{API_NOT_READY_TITLE}</div>
          <div className="text-[12px] text-ink-500 break-words">{API_NOT_READY_HINT}</div>
          <div className="text-[11px] text-ink-500">GET /api/demand-map?days={days} 返回 404</div>
        </div>
      ) : forms.length === 0 ? (
        <div className="glass-panel p-8 text-center text-[12.5px] text-ink-500">接口已就绪，但当前窗口没有可显示的格子</div>
      ) : (
        <div className="space-y-4" data-demand="forms">
          {forms.map(f => (
            <FormHeatmap key={f.form} form={f} legend={legend} selectedId={selectedId}
              onOpen={(form, cell) => setPicked({ form, cell })} />
          ))}
        </div>
      )}

      {/* ---------- 不可得（固定位置：页尾独立区块，任何状态都渲染） ---------- */}
      <UnavailablePanel items={unavailable} />

      {/* ---------- 证据抽屉 ---------- */}
      {picked && evidence && drawerReady && (
        <EvidenceDrawer evidence={evidence} windowTxt={windowTxt} legend={legend}
          onClose={() => setPicked(null)} />
      )}
    </section>
  );
}