'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { api, errToLog, type InspirationListItem, type InspirationListResp, type InspirationStatusResp } from '@/lib/api';
import { fmtElapsed, formatDateTime, parseTime, relativeTime } from '@/lib/time';
import {
  INSPIRATION_STATUS, RUN_STATUS, STAGE_LABEL,
  sourceEffectiveHint, sourceEffectiveUrl, sourceTypeLabel, stageLabel, toneChipStyle, triggerLabel,
} from '@/lib/inspiration';
import { PASSED_TOOLTIP, originalityChipClass, originalityChipStyle, originalityMeta } from '@/lib/drama';
import { NOVEL_GENRES } from '@/lib/novelGenres';
import DemandMapPage from '@/components/DemandMapPage';
import NamingTab from '@/components/NamingTab';

/* ============================================================
   灵感 · 列表页（灵感库 / 来源管理 / 运行记录）
   规范：docs/design-language.md + docs/inspiration-ps.md §5.1/5.5/5.6
   ============================================================ */

function goto(hash: string) {
  if (typeof window !== 'undefined') window.location.hash = hash;
}
function errMsg(e: unknown): string {
  return String((errToLog(e) as any)?.message || e || '未知错误').replace(/^HTTP \d+:\s*/, '');
}
function notifyInspirationRefreshed() {
  window.dispatchEvent(new CustomEvent('app:inspiration-refreshed'));
}

// ---------------- Toast（右下角，与 NovelPage 同款） ----------------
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

// ---------------- 确认弹窗 ----------------
function ConfirmDialog({ open, title, desc, confirmText = '确认', danger, onConfirm, onCancel }: {
  open: boolean; title: string; desc?: string; confirmText?: string; danger?: boolean; onConfirm: () => void; onCancel: () => void;
}) {
  if (!open) return null;
  // portal 挂 body：design-language §3.7 硬规则
  if (typeof document === 'undefined') return null;
  return createPortal(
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
    </div>,
    document.body
  );
}

// ---------------- 状态胶囊 / 进度条 ----------------
function StatusChip({ status }: { status: string }) {
  const meta = INSPIRATION_STATUS[(status as keyof typeof INSPIRATION_STATUS)] ?? { label: status || '—', tone: 'muted' as const };
  const s = toneChipStyle(meta.tone);
  return (
    <span className="chip" style={{ background: s.background, color: s.color }}>
      <span className="badge-dot" style={{ backgroundColor: s.color }} />
      {meta.label}
    </span>
  );
}

function RunStatusBadge({ status }: { status: string }) {
  const d = RUN_STATUS[status] ?? { label: status || '—', bg: 'rgba(var(--status-muted-bg),0.12)', color: 'rgb(var(--status-muted-fg))' };
  return (
    <span className={`chip ${d.pulse ? 'animate-pulse-soft' : ''}`} style={{ background: d.bg, color: d.color }}>
      <span className="badge-dot" style={{ backgroundColor: d.color }} />
      {d.label}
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

// ---------------- 状态横幅（生成中 / 熔断 / 功能关闭） ----------------
function StatusBanners({ status, onResetCircuit, resetting }: {
  status: InspirationStatusResp | null; onResetCircuit: () => void; resetting: boolean;
}) {
  if (!status) return null;
  if (!status.enabled) {
    return (
      <div className="glass-panel px-4 py-3 flex items-center gap-2.5 text-[13px]"
        style={{ borderColor: 'rgba(var(--status-muted-bg),0.4)' }}>
        <span className="badge-dot shrink-0" style={{ background: 'rgb(var(--status-muted-fg))' }} />
        <span className="text-ink-600">灵感功能已在系统设置中关闭，自动与手动生成均暂停。可在「系统 → 设置」中开启。</span>
      </div>
    );
  }
  return (
    <>
      {status.circuit_open && (
        <div className="glass-panel px-4 py-3 flex items-center gap-2.5 text-[13px] flex-wrap"
          style={{ background: 'rgba(var(--status-warn-bg),0.07)', borderColor: 'rgba(var(--status-warn-bg),0.4)' }}>
          <span className="badge-dot shrink-0 animate-pulse-soft" style={{ background: 'rgb(var(--status-warn-dot))' }} />
          <span className="text-ink-700 flex-1 min-w-0">
            灵感生成已熔断：连续失败 <b className="tabular-nums">{status.consecutive_failures ?? 0}</b> 次，自动运行已暂停。
          </span>
          <button className="btn-ghost !py-1 !px-2.5 text-[11.5px] shrink-0" onClick={onResetCircuit} disabled={resetting}>
            {resetting ? '重置中…' : '重置熔断'}
          </button>
        </div>
      )}
      {status.running && (
        <div className="glass-panel px-4 py-3 flex items-center gap-3 flex-wrap"
          style={{ background: 'rgba(var(--status-info-bg),0.06)', borderColor: 'rgba(var(--status-info-bg),0.35)' }}>
          <span className="inline-flex items-center gap-2 text-[13px] text-white shrink-0">
            <span className="w-3.5 h-3.5 border-2 border-brand-400 border-t-transparent rounded-full animate-spin" />
            正在生成灵感 · 阶段：{stageLabel(status.current_run?.stage)}
            {typeof status.current_run?.progress === 'number' && (
              <span className="text-ink-500 tabular-nums">{Math.max(0, Math.min(100, status.current_run.progress))}%</span>
            )}
          </span>
          <div className="flex-1 min-w-[120px] max-w-[280px]">
            <Bar percent={typeof status.current_run?.progress === 'number' ? status.current_run.progress : 0}
              indeterminate={typeof status.current_run?.progress !== 'number'} />
          </div>
        </div>
      )}
    </>
  );
}

// ---------------- 日期工具（本地日期，不做时区换算） ----------------
function localDateStr(d: Date): string {
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}
function defaultDateRange(): { from: string; to: string } {
  const to = new Date();
  const from = new Date();
  from.setDate(from.getDate() - 29); // 默认近 30 天
  return { from: localDateStr(from), to: localDateStr(to) };
}

/* ============================ 主页面 ============================ */
type TabKey = 'library' | 'demand-map' | 'naming' | 'sources' | 'runs';
// W387：需求地图并入灵感页作为标签（灵感库之后，保持「先看哪里缺，再生成选题」的决策链）
// W396：起名模块并入灵感页标签（需求地图之后、来源管理之前）
const TABS: { key: TabKey; label: string }[] = [
  { key: 'library', label: '灵感库' },
  { key: 'demand-map', label: '需求地图' },
  { key: 'naming', label: '起名' },
  { key: 'sources', label: '来源管理' },
  { key: 'runs', label: '运行记录' },
];

export default function InspirationPage({ initialTab }: { initialTab?: 'demand-map' } = {}) {
  const { push, view } = useToasts();
  // #/demand-map 旧地址默认选中「需求地图」；直接打开 #/inspiration 默认「灵感库」
  const [tab, setTab] = useState<TabKey>(initialTab === 'demand-map' ? 'demand-map' : 'library');
  const [status, setStatus] = useState<InspirationStatusResp | null>(null);
  const [generating, setGenerating] = useState(false);
  const [resetting, setResetting] = useState(false);
  // 运行结束（running → idle）后通知列表刷新
  const [reloadSignal, setReloadSignal] = useState(0);
  const prevRunning = useRef(false);
  // 来源编辑弹窗（新增按钮在标题区，弹窗状态上提）
  const [sourceDlg, setSourceDlg] = useState<null | { mode: 'create' } | { mode: 'edit'; source: Record<string, any> }>(null);
  // W386：新增 api 源时没有本条记录，用列表里现有 api 源的「系统搜索通道」信息给提示
  const [apiSourceHint, setApiSourceHint] = useState<{ effective_url: string; provider: string }>(
    { effective_url: '', provider: '' },
  );

  const loadStatus = useCallback(async () => {
    try {
      const d = await api.inspirationStatus();
      setStatus(d);
      if (prevRunning.current && !d.running) {
        // 一次运行刚结束：刷新列表与顶栏胶囊
        setReloadSignal(n => n + 1);
        notifyInspirationRefreshed();
      }
      prevRunning.current = !!d.running;
    } catch { /* 状态接口失败不打扰主流程，列表区有自己的错误态 */ }
  }, []);

  useEffect(() => {
    loadStatus();
    const id = setInterval(loadStatus, 5000);
    return () => clearInterval(id);
  }, [loadStatus]);

  const generate = useCallback(async () => {
    if (!status || status.running || !status.enabled) return;
    setGenerating(true);
    try {
      await api.inspirationGenerate();
      push('info', '已开始生成灵感', '完成后会自动出现在灵感库中');
      prevRunning.current = true; // 立刻进入「运行中」视觉，等下一次轮询确认
      loadStatus();
    } catch (e: any) {
      push('error', '生成任务未启动', errMsg(e));
    } finally { setGenerating(false); }
  }, [status, push, loadStatus]);

  const resetCircuit = useCallback(async () => {
    setResetting(true);
    try {
      await api.inspirationResetCircuit();
      push('success', '熔断已重置', '自动生成恢复运行');
      loadStatus();
    } catch (e: any) {
      push('error', '重置失败', errMsg(e));
    } finally { setResetting(false); }
  }, [push, loadStatus]);

  // 「刷新」按钮：通知当前 Tab 重新拉取（reloadSignal 由各 Tab 的 useEffect 消费）
  const refreshCurrent = useCallback(() => {
    setReloadSignal(n => n + 1);
  }, []);

  // W387：selectTab 主动离开需求地图时置位，避免下面的同步 effect 把用户刚选的标签改回灵感库
  const leavingDemandRef = useRef(false);

  // W387：主内容实例在 #/inspiration ↔ #/demand-map 间共用（不重挂载），
  // 从外部/后退进入 #/demand-map 时同步到需求地图标签（从需求地图切走时不回跳）
  useEffect(() => {
    if (initialTab === 'demand-map') { setTab('demand-map'); return; }
    if (leavingDemandRef.current) { leavingDemandRef.current = false; return; }
    // 到达 #/inspiration 而当前仍停在需求地图（如浏览器后退）→ 回到默认「灵感库」
    setTab(prev => (prev === 'demand-map' ? 'library' : prev));
  }, [initialTab]);

  // W387：标签与地址同步——选需求地图 → #/demand-map；从需求地图切到其它标签 → 回到 #/inspiration
  const selectTab = useCallback((key: TabKey) => {
    if (typeof window !== 'undefined') {
      const cur = window.location.hash.replace(/^#/, '');
      const inDemand = cur === '/demand-map' || cur === '/demand-map/';
      if (key === 'demand-map') {
        if (!inDemand) window.location.hash = '/demand-map';
      } else if (inDemand) {
        leavingDemandRef.current = true;
        window.location.hash = '/inspiration';
      }
    }
    setTab(key);
  }, []);

  const running = !!status?.running;

  return (
    <div className="space-y-5">
      {view}

      {/* 标题区 */}
      <div className="flex items-end justify-between gap-4 flex-wrap animate-fade-in">
        <div className="min-w-0">
          <h1 className="headline-lg text-[22px] sm:text-[24px]">灵感</h1>
          <p className="text-sm text-ink-500 mt-1">每天一条可执行选题，一键开启小说或漫剧创作。</p>
        </div>
        <div className="flex items-center gap-2 shrink-0">
          {tab !== 'demand-map' && <button className="btn-ghost" onClick={refreshCurrent}>刷新</button>}
          {tab === 'library' && (
            <button className="btn-primary" onClick={generate}
              disabled={generating || running || !status?.enabled}
              title={!status?.enabled ? '灵感功能已在设置中关闭' : running ? '已有生成任务在运行中' : '立即手动生成一条灵感'}>
              {generating ? '正在启动…' : '立即生成'}
            </button>
          )}
          {tab === 'sources' && (
            <button className="btn-primary" onClick={() => setSourceDlg({ mode: 'create' })}>＋ 新增来源</button>
          )}
        </div>
      </div>

      {/* 状态横幅：功能关闭 / 熔断 / 生成中 */}
      <StatusBanners status={status} onResetCircuit={resetCircuit} resetting={resetting} />

      {/* Tabs */}
      <div className="glass-panel !p-1.5 overflow-x-auto">
        <div className="flex items-center gap-1 py-0.5">
          {TABS.map(t => (
            <button key={t.key} onClick={() => selectTab(t.key)}
              className={`tab-indicator shrink-0 whitespace-nowrap ${tab === t.key ? 'text-white' : 'text-ink-500 hover:text-ink-800'}`}
              style={tab === t.key ? { background: 'rgb(var(--brand-600))' } : undefined}>{t.label}</button>
          ))}
        </div>
      </div>

      {tab === 'library' && <LibraryTab reloadSignal={reloadSignal} push={push} onGenerate={generate} canGenerate={!!status?.enabled && !running} />}
      {/* W387：内嵌需求地图（embedded 隐藏它自带的大标题，避免双重页头；其余内容不变） */}
      {tab === 'demand-map' && <DemandMapPage embedded />}
      {/* W396：起名（W393 合同；后端未就绪时 NamingTab 内部显示「起名服务未就绪」） */}
      {tab === 'naming' && <NamingTab push={push} reloadSignal={reloadSignal} />}
      {tab === 'sources' && <SourcesTab reloadSignal={reloadSignal} push={push}
        onEdit={s => setSourceDlg({ mode: 'edit', source: s })} onApiHint={setApiSourceHint} />}
      {tab === 'runs' && <RunsTab reloadSignal={reloadSignal} push={push} />}

      {/* 来源 新增/编辑 弹窗 */}
      {sourceDlg && (
        <SourceDialog
          mode={sourceDlg.mode}
          source={'source' in sourceDlg ? sourceDlg.source : null}
          apiHint={apiSourceHint}
          onClose={() => setSourceDlg(null)}
          push={push}
          onSaved={() => { setSourceDlg(null); setReloadSignal(n => n + 1); }}
          onDeleted={() => { setSourceDlg(null); setReloadSignal(n => n + 1); }}
        />
      )}
    </div>
  );
}

/* ============================ Tab 1：灵感库 ============================ */
type LibraryFilters = {
  date_from: string; date_to: string; status: string; genre_major: string; q: string; sort: 'date_desc' | 'score_desc';
};

function LibraryTab({ reloadSignal, push, onGenerate, canGenerate }: {
  reloadSignal: number; push: (t: Toast['type'], title: string, desc?: string) => void; onGenerate: () => void; canGenerate: boolean;
}) {
  const range = defaultDateRange();
  const [filters, setFilters] = useState<LibraryFilters>({
    date_from: range.from, date_to: range.to, status: '', genre_major: '', q: '', sort: 'date_desc',
  });
  const [qInput, setQInput] = useState('');
  const [page, setPage] = useState(1);
  // W284：重复项始终折叠（用户认为不需要开关）。后端 include_duplicates 参数保留，前端不再暴露。
  const [data, setData] = useState<InspirationListResp | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');

  const updateFilter = (patch: Partial<LibraryFilters>) => {
    setFilters(f => ({ ...f, ...patch }));
    setPage(1);
  };

  const load = useCallback(async () => {
    setLoading(true); setError('');
    try {
      const d = await api.inspirationList({
        page, page_size: 20,
        status: filters.status || undefined,
        genre_major: filters.genre_major || undefined,
        q: filters.q || undefined,
        date_from: filters.date_from || undefined,
        date_to: filters.date_to || undefined,
        // §5.1 要求支持「综合推荐」降序；§7.1 未定义参数名，作为可选扩展传给后端
        sort: filters.sort === 'score_desc' ? 'score_total' : undefined,
        // 不传 include_duplicates → 后端默认只给 canonical（重复项折叠）
      });
      setData(d);
      // W278：这里不再广播 app:inspiration-refreshed。列表加载完成 ≠ 数据变了，
      // 每次挂载/筛选都广播会让顶栏每次导航都重打一遍计数。真实变更各有自己的广播：
      // 一次生成刚结束（上面 prevRunning 分支）与详情页的创建/淘汰/重新生成/保存/状态同步。
    } catch (e) {
      setError(errMsg(e));
    } finally { setLoading(false); }
  }, [page, filters]);

  useEffect(() => { load(); }, [load, reloadSignal]);

  const items = data?.items || [];
  const total = data?.total ?? 0;
  const totalPages = Math.max(1, Math.ceil(total / 20));
  const hasFilter = !!(filters.status || filters.genre_major || filters.q
    || filters.date_from !== range.from || filters.date_to !== range.to);

  const selCls = 'input !py-1.5 !px-2.5 text-[12px] w-auto';

  return (
    <div className="space-y-3">
      {/* 筛选行 */}
      <div className="glass-panel px-3.5 py-2.5 flex flex-wrap items-center gap-2">
        <input type="date" className={`${selCls} !px-2`} value={filters.date_from}
          onChange={e => updateFilter({ date_from: e.target.value })} aria-label="开始日期" />
        <span className="text-ink-500 text-[11px]">至</span>
        <input type="date" className={`${selCls} !px-2`} value={filters.date_to}
          onChange={e => updateFilter({ date_to: e.target.value })} aria-label="结束日期" />
        <select className={selCls} value={filters.status} onChange={e => updateFilter({ status: e.target.value })} aria-label="状态">
          <option value="">全部状态</option>
          <option value="new">待评估</option>
          <option value="adopted">已采用</option>
          <option value="rejected">已淘汰</option>
          <option value="superseded">已替代</option>
        </select>
        <select className={selCls} value={filters.genre_major} onChange={e => updateFilter({ genre_major: e.target.value })} aria-label="题材大类">
          <option value="">全部题材</option>
          {NOVEL_GENRES.map(g => <option key={g.name} value={g.name}>{g.name}</option>)}
        </select>
        <select className={selCls} value={filters.sort} onChange={e => updateFilter({ sort: e.target.value as LibraryFilters['sort'] })} aria-label="排序">
          <option value="date_desc">日期倒序</option>
          <option value="score_desc">综合推荐降序</option>
        </select>
        <span className="flex-1" />
        <input className="input !py-1.5 text-[12px] w-40 sm:w-52" placeholder="搜索标题 / 卖点" value={qInput}
          onChange={e => setQInput(e.target.value)}
          onKeyDown={e => { if (e.key === 'Enter') updateFilter({ q: qInput.trim() }); }} aria-label="关键词" />
        <button className="btn-ghost !py-1 !px-2.5 text-[11.5px]" onClick={() => updateFilter({ q: qInput.trim() })}>搜索</button>
      </div>

      {/* 列表 */}
      <div className="glass-panel !p-0 overflow-hidden">
        {loading && items.length === 0 ? (
          <div className="p-6 space-y-3">{[1, 2, 3, 4, 5].map(i => <div key={i} className="skeleton h-10 w-full" />)}</div>
        ) : error ? (
          <div className="p-8 text-center">
            <div className="text-[13px] text-ink-700">灵感列表加载失败</div>
            <div className="text-[12px] text-ink-500 mt-1 break-words">{error}</div>
            <button className="btn-ghost mt-3" onClick={load}>重试</button>
          </div>
        ) : items.length === 0 ? (
          hasFilter ? (
            <div className="py-14 text-center">
              <div className="text-[13px] text-ink-500">没有符合条件的灵感</div>
              <button className="btn-ghost mt-3" onClick={() => {
                const r = defaultDateRange();
                setFilters({ date_from: r.from, date_to: r.to, status: '', genre_major: '', q: '', sort: 'date_desc' });
                setQInput(''); setPage(1);
              }}>清除筛选</button>
            </div>
          ) : (
            <div className="py-16 text-center">
              <div className="text-[15px] text-ink-700 font-medium">还没有灵感</div>
              <div className="text-[12.5px] text-ink-500 mt-1">每天 05:00 自动生成一条，也可以立即手动生成。</div>
              <button className="btn-primary mt-4" onClick={onGenerate} disabled={!canGenerate}>立即生成</button>
            </div>
          )
        ) : (
          <>
            <div className="overflow-x-auto">
              <table className="w-full text-[13px]">
                <thead>
                  <tr className="text-left text-ink-500 border-b border-ink-300/70">
                    <th className="px-4 py-2.5 font-medium w-[104px]">日期</th>
                    <th className="px-4 py-2.5 font-medium">标题</th>
                    <th className="px-4 py-2.5 font-medium hidden md:table-cell">一句话卖点</th>
                    <th className="px-4 py-2.5 font-medium hidden sm:table-cell">题材</th>
                    <th className="px-4 py-2.5 font-medium w-[110px]">综合推荐</th>
                    <th className="px-4 py-2.5 font-medium w-[110px]">状态</th>
                  </tr>
                </thead>
                <tbody>
                  {items.map((it: InspirationListItem) => {
                    const score = Number(it.score_total ?? 0);
                    return (
                      <tr key={it.id} tabIndex={0}
                        onClick={() => goto(`#/inspiration/${it.id}`)}
                        onKeyDown={e => { if (e.key === 'Enter') goto(`#/inspiration/${it.id}`); }}
                        className="border-b border-ink-300/40 hover:bg-ink-200/40 transition-colors cursor-pointer">
                        <td className="px-4 py-3 text-ink-600 tabular-nums whitespace-nowrap">{it.item_date || '—'}</td>
                        <td className="px-4 py-3 text-white truncate max-w-[220px]">{it.title || '(未命名)'}</td>
                        <td className="px-4 py-3 text-ink-600 truncate max-w-[280px] hidden md:table-cell">{it.logline || '—'}</td>
                        <td className="px-4 py-3 text-ink-600 whitespace-nowrap hidden sm:table-cell">
                          {it.genre_major || '—'}{it.genre_minor ? ` · ${it.genre_minor}` : ''}
                        </td>
                        <td className="px-4 py-3">
                          <div className="flex items-center gap-2">
                            <div className="flex-1"><Bar percent={score} /></div>
                            <span className="text-[11px] text-ink-600 tabular-nums w-7 text-right">{score}</span>
                          </div>
                        </td>
                        <td className="px-4 py-3">
                          <div className="flex items-center gap-1.5 flex-wrap">
                            <StatusChip status={it.status} />
                            {(() => {
                              const st0 = String((it as any).originality_status || 'unchecked');
                              const m = originalityMeta(st0);
                              const st = originalityChipStyle(st0);
                              const isPassed = st0 === 'passed';
                              const chip = (
                                <span className={originalityChipClass()}
                                  style={st}
                                  aria-label={isPassed ? `${m.label}：${PASSED_TOOLTIP}` : undefined}>
                                  <span className="badge-dot" style={{ backgroundColor: st.color }} />
                                  {m.label}
                                </span>
                              );
                              if (!isPassed) return chip;
                              // R13：passed 只是「机器没找到重合」，悬停 / 聚焦时展开说明
                              return (
                                <span className="relative inline-flex group">
                                  {chip}
                                  <span role="tooltip"
                                    className="pointer-events-none absolute right-0 top-full z-50 mt-1.5 hidden w-[260px] group-hover:block has-[:focus-visible]:block rounded-lg px-2.5 py-2 text-[11px] leading-4 whitespace-normal"
                                    style={{ background: 'rgb(var(--ink-100))', border: '1px solid rgb(var(--ink-300))', color: 'rgb(var(--ink-600))' }}>
                                    {PASSED_TOOLTIP}
                                  </span>
                                </span>
                              );
                            })()}
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
            {/* 分页 */}
            <div className="px-4 py-2.5 flex items-center justify-between gap-3 border-t border-ink-300/70">
              <div className="text-[11px] text-ink-500 tabular-nums">共 {total.toLocaleString()} 条 · 第 {page} / {totalPages} 页</div>
              <div className="flex items-center gap-2">
                <button className="btn-ghost !py-1 !px-2.5 text-[11.5px]" disabled={page <= 1} onClick={() => setPage(p => Math.max(1, p - 1))}>上一页</button>
                <button className="btn-ghost !py-1 !px-2.5 text-[11.5px]" disabled={page >= totalPages} onClick={() => setPage(p => p + 1)}>下一页</button>
              </div>
            </div>
          </>
        )}
      </div>
    </div>
  );
}

/* ============================ Tab 2：来源管理 ============================ */
function SourcesTab({ reloadSignal, push, onEdit, onApiHint }: {
  reloadSignal: number; push: (t: Toast['type'], title: string, desc?: string) => void; onEdit: (s: Record<string, any>) => void;
  /** W386：把列表里 api 源的「系统搜索通道」信息交给新增弹窗做提示 */
  onApiHint?: (h: { effective_url: string; provider: string }) => void;
}) {
  const [items, setItems] = useState<Record<string, any>[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');

  const load = useCallback(async () => {
    setLoading(true); setError('');
    try {
      const d = await api.inspirationSources();
      const list = Array.isArray(d) ? d : (d?.items || []);
      setItems(list);
    } catch (e) {
      setError(errMsg(e));
    } finally { setLoading(false); }
  }, []);

  useEffect(() => { load(); }, [load, reloadSignal]);
  // W386：新增 api 源时没有本条记录，用现有 api 源的 effective_url / search_provider 做提示
  useEffect(() => {
    if (!onApiHint) return;
    const api = items.find(s => s.source_type === 'api');
    onApiHint({
      effective_url: String(api?.effective_url || ''),
      provider: String(api?.search_provider || ''),
    });
  }, [items, onApiHint]);

  return (
    <div className="glass-panel !p-0 overflow-hidden">
      {loading && items.length === 0 ? (
        <div className="p-6 space-y-3">{[1, 2, 3, 4].map(i => <div key={i} className="skeleton h-10 w-full" />)}</div>
      ) : error ? (
        <div className="p-8 text-center">
          <div className="text-[13px] text-ink-700">来源列表加载失败</div>
          <div className="text-[12px] text-ink-500 mt-1 break-words">{error}</div>
          <button className="btn-ghost mt-3" onClick={load}>重试</button>
        </div>
      ) : items.length === 0 ? (
        <div className="py-14 text-center">
          <div className="text-[13px] text-ink-500">还没有采集来源，灵感无法生成</div>
        </div>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-[13px]">
            <thead>
              <tr className="text-left text-ink-500 border-b border-ink-300/70">
                <th className="px-4 py-2.5 font-medium">名称</th>
                <th className="px-4 py-2.5 font-medium w-[110px]">类型</th>
                <th className="px-4 py-2.5 font-medium hidden md:table-cell">地址</th>
                <th className="px-4 py-2.5 font-medium w-[76px]">启用</th>
                <th className="px-4 py-2.5 font-medium w-[120px] hidden sm:table-cell">最近抓取</th>
                <th className="px-4 py-2.5 font-medium w-[96px]">状态</th>
              </tr>
            </thead>
            <tbody>
              {items.map(s => {
                const enabled = !!s.enabled;
                const okStatus = s.last_status === 'ok';
                return (
                  <tr key={s.id} tabIndex={0}
                    onClick={() => onEdit(s)}
                    onKeyDown={e => { if (e.key === 'Enter') onEdit(s); }}
                    className="border-b border-ink-300/40 hover:bg-ink-200/40 transition-colors cursor-pointer">
                    <td className="px-4 py-3 text-white truncate max-w-[180px]">{s.name || '(未命名)'}</td>
                    <td className="px-4 py-3 text-ink-600 whitespace-nowrap">{sourceTypeLabel(s.source_type, s.search_provider)}</td>
                    {/* W386：地址列显示实际检索地址（api 源 = effective_url；字段缺失回退 url） */}
                    <td className="px-4 py-3 text-ink-500 truncate max-w-[260px] hidden md:table-cell"
                      title={sourceEffectiveUrl(s)}>{sourceEffectiveUrl(s) || '—'}</td>
                    <td className="px-4 py-3">
                      <span className="inline-flex items-center gap-1.5 text-[12px]" style={{ color: enabled ? 'rgb(var(--status-success-fg))' : 'rgb(var(--ink-500))' }}>
                        <span className="badge-dot" style={{ background: enabled ? 'rgb(var(--status-success-dot))' : 'rgb(var(--status-muted-dot))' }} />
                        {enabled ? '启用' : '停用'}
                      </span>
                    </td>
                    <td className="px-4 py-3 text-ink-500 whitespace-nowrap hidden sm:table-cell">{s.last_fetch_at ? relativeTime(s.last_fetch_at) : '—'}</td>
                    <td className="px-4 py-3">
                      {s.last_status ? (
                        <span className="chip" style={{
                          background: okStatus ? 'rgba(var(--status-success-bg),0.12)' : 'rgba(var(--status-error-bg),0.12)',
                          color: okStatus ? 'rgb(var(--status-success-fg))' : 'rgb(var(--status-error-fg))',
                        }} title={String(s.last_error || '')}>
                          <span className="badge-dot" style={{ backgroundColor: okStatus ? 'rgb(var(--status-success-fg))' : 'rgb(var(--status-error-fg))' }} />
                          {okStatus ? '正常' : '异常'}
                        </span>
                      ) : <span className="text-ink-500">—</span>}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

/* -------- 来源 新增/编辑 弹窗（§5.5） -------- */
function safeParseJson(text: string): { ok: true; value: any } | { ok: false; error: string } {
  const t = text.trim();
  if (!t) return { ok: true, value: {} };
  try { return { ok: true, value: JSON.parse(t) }; }
  catch (e: any) { return { ok: false, error: String(e?.message || 'JSON 格式错误') }; }
}

function SourceDialog({ mode, source, apiHint, onClose, push, onSaved, onDeleted }: {
  mode: 'create' | 'edit';
  source: Record<string, any> | null;
  /** W386：新增 api 源时当前系统搜索通道（来自来源列表；后端未就绪时可能为空） */
  apiHint?: { effective_url?: string; provider?: string };
  onClose: () => void;
  push: (t: Toast['type'], title: string, desc?: string) => void;
  onSaved: () => void;
  onDeleted: () => void;
}) {
  const isEdit = mode === 'edit';
  const normCfg = (v: any): string => {
    if (v == null) return '';
    if (typeof v === 'string') return v.trim() === '{}' ? '' : v;
    try { return JSON.stringify(v, null, 2); } catch { return String(v); }
  };
  const [name, setName] = useState(String(source?.name || ''));
  const [sourceType, setSourceType] = useState<'rss' | 'html' | 'api'>(
    (['rss', 'html', 'api'] as const).includes(source?.source_type) ? source!.source_type : 'rss'
  );
  const [url, setUrl] = useState(String(source?.url || ''));
  const [weight, setWeight] = useState<number>(() => {
    const w = Number(source?.weight);
    return Number.isFinite(w) && w > 0 ? w : 1.0;
  });
  const [enabled, setEnabled] = useState(source ? !!source.enabled : true);
  const [configText, setConfigText] = useState(() => (isEdit ? normCfg(source?.config_json) : ''));
  const [headersText, setHeadersText] = useState(() => (isEdit ? normCfg(source?.headers_json) : ''));
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<null | { ok: boolean; count: number; samples: string[]; elapsed_ms: number; error?: string }>(null);
  const [confirmDel, setConfirmDel] = useState(false);

  const configPlaceholder = sourceType === 'html'
    ? '{\n  "item_selector": "ul.list li",\n  "title_selector": "a.title",\n  "link_selector": "a.title",\n  "date_selector": "span.date",\n  "summary_selector": "p.intro",\n  "base_url": "https://example.com"\n}'
    : sourceType === 'api'
      ? '{ "query": "漫剧 爆款 题材", "max_results": 20 }'
      : 'RSS 源可留空';

  const save = async () => {
    setError('');
    if (!name.trim()) { setError('请填写来源名称。'); return; }
    if (!/^https?:\/\/.+/i.test(url.trim())) { setError('地址必须是 http/https 开头的 URL。'); return; }
    if (!Number.isFinite(weight) || weight < 0.1 || weight > 3.0) { setError('权重需在 0.1–3.0 之间。'); return; }
    const cfg = safeParseJson(configText);
    if (!cfg.ok) { setError(`配置 JSON 格式错误：${cfg.error}`); return; }
    const hdr = safeParseJson(headersText);
    if (!hdr.ok) { setError(`请求头 JSON 格式错误：${hdr.error}`); return; }
    if (sourceType === 'html') {
      const c = cfg.value || {};
      const missing = ['item_selector', 'title_selector', 'link_selector'].filter(k => !c[k]);
      if (missing.length) { setError(`HTML 类型必须配置选择器：${missing.join('、')}`); return; }
    }
    const body = {
      name: name.trim(), source_type: sourceType, url: url.trim(),
      weight, enabled, config_json: cfg.value || {}, headers_json: hdr.value || {},
    };
    setBusy(true);
    try {
      if (isEdit && source?.id != null) await api.inspirationSourcePatch(source.id, body);
      else await api.inspirationSourceCreate(body);
      push('success', isEdit ? '来源已保存' : '来源已新增', name.trim());
      onSaved();
    } catch (e: any) {
      setError(errMsg(e));
    } finally { setBusy(false); }
  };

  const test = async () => {
    if (source?.id == null) return;
    setTesting(true); setTestResult(null);
    try {
      const r = await api.inspirationSourceTest(source.id);
      setTestResult(r);
    } catch (e: any) {
      setTestResult({ ok: false, count: 0, samples: [], elapsed_ms: 0, error: errMsg(e) });
    } finally { setTesting(false); }
  };

  const doDelete = async () => {
    if (source?.id == null) return;
    setBusy(true);
    try {
      await api.inspirationSourceDelete(source.id);
      push('success', '来源已删除', String(source.name || ''));
      setConfirmDel(false);
      onDeleted();
    } catch (e: any) {
      setConfirmDel(false);
      setError(errMsg(e));
    } finally { setBusy(false); }
  };

  const typeChip = (active: boolean) => ({
    borderRadius: 'var(--radius-sm)',
    background: active ? 'rgba(var(--brand-600),0.9)' : 'rgb(var(--ink-200))',
    color: active ? 'rgb(var(--color-white))' : 'rgb(var(--ink-700))',
    border: `1px solid ${active ? 'rgba(var(--brand-400),0.7)' : 'rgb(var(--ink-300))'}`,
  });

  // portal 挂 body：design-language §3.7 硬规则（父级动画 transform 会让 fixed 相对容器定位）
  if (typeof document === 'undefined') return null;
  return (
    <>
      {createPortal(
        <div className="fixed inset-0 z-[70] grid place-items-center p-4" style={{ background: 'rgba(0,0,0,0.72)' }}
          onMouseDown={() => { if (!busy) onClose(); }}>
        <div className="bg-ink-100 border border-ink-300 w-full max-w-[640px] max-h-[93vh] overflow-hidden flex flex-col animate-scale-in shadow-[0_30px_80px_-20px_rgba(0,0,0,0.9)]"
          style={{ borderRadius: 'var(--radius-md)' }}
          onMouseDown={e => e.stopPropagation()} role="dialog" aria-modal="true" aria-label={isEdit ? '编辑来源' : '新增来源'}>
          {/* 标题栏 */}
          <div className="relative shrink-0 px-5 py-3.5 flex items-center justify-between"
            style={{ borderBottom: '1px solid rgb(var(--ink-300))', background: 'rgb(var(--ink-50))' }}>
            <h3 className="text-[15px] font-semibold text-white">{isEdit ? '编辑来源' : '新增来源'}</h3>
            <button type="button" onClick={onClose} disabled={busy} aria-label="关闭"
              className="w-7 h-7 grid place-items-center transition-all text-ink-600 hover:text-ink-900 hover:bg-ink-200"
              style={{ borderRadius: 'var(--radius-xs)' }}>
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><line x1="18" y1="6" x2="6" y2="18" /><line x1="6" y1="6" x2="18" y2="18" /></svg>
            </button>
          </div>

          {/* 内容 */}
          <div className="flex-1 min-h-0 overflow-y-auto px-5 py-4 space-y-4">
            <div>
              <label className="block text-[12px] font-medium text-white mb-1.5">名称 <span className="text-ink-500 font-normal">必填</span></label>
              <input className="input" value={name} onChange={e => setName(e.target.value)} placeholder="如：起点月票榜" maxLength={128} />
            </div>
            <div>
              <div className="text-[12px] font-medium text-white mb-1.5">类型</div>
              <div className="flex flex-wrap gap-2">
                {(['rss', 'html', 'api'] as const).map(t => (
                  <button key={t} type="button" className="px-3 py-1.5 text-[12px] transition-all" style={typeChip(sourceType === t)}
                    onClick={() => setSourceType(t)} disabled={busy}>
                    {sourceTypeLabel(t)}
                  </button>
                ))}
              </div>
            </div>
            <div>
              <label className="block text-[12px] font-medium text-white mb-1.5">地址 <span className="text-ink-500 font-normal">http/https</span></label>
              <input className="input" value={url} onChange={e => setUrl(e.target.value)} placeholder="https://example.com/list" maxLength={1024} />
              {/* W386：api 源的实际检索地址由系统搜索通道决定，改这里只改记录，避免误解 */}
              {sourceType === 'api' && (
                <div className="mt-1.5 text-[11px] leading-5 text-ink-500" data-source-effective-hint>
                  {sourceEffectiveHint(
                    // 只有原本就是 api 的来源才用本条通道信息；从 rss/html 改成 api 时看系统当前通道
                    String((source?.source_type === 'api' ? source?.effective_url : '') || apiHint?.effective_url || ''),
                    String((source?.source_type === 'api' ? source?.search_provider : '') || apiHint?.provider || ''),
                  )}
                </div>
              )}
            </div>
            <div className="grid grid-cols-2 gap-3">
              <div>
                <label className="block text-[12px] font-medium text-white mb-1.5">权重 <span className="text-ink-500 font-normal">0.1–3.0</span></label>
                <input type="number" min={0.1} max={3} step={0.1} className="input" value={weight}
                  onChange={e => setWeight(Number(e.target.value))} />
              </div>
              <div>
                <label className="block text-[12px] font-medium text-white mb-1.5">启用</label>
                <button type="button" role="switch" aria-checked={enabled} onClick={() => setEnabled(v => !v)} disabled={busy}
                  className="w-full flex items-center gap-2.5 px-1 py-1.5 text-[12px]"
                  style={{ color: 'rgb(var(--ink-700))' }}>
                  <span className="relative inline-block w-8 h-[18px] rounded-full transition-colors"
                    style={{ background: enabled ? 'rgb(var(--brand-600))' : 'rgb(var(--ink-400))' }}>
                    <span className="absolute top-[2px] w-[14px] h-[14px] rounded-full bg-white transition-all"
                      style={{ left: enabled ? 16 : 2 }} />
                  </span>
                  {enabled ? '参与采集与打分' : '停用，不参与采集'}
                </button>
              </div>
            </div>
            <div>
              <div className="flex items-center justify-between gap-2 mb-1.5">
                <label className="text-[12px] font-medium text-white">
                  配置 JSON {sourceType === 'html' && <span className="text-ink-500 font-normal">HTML 类型必填选择器</span>}
                </label>
                {isEdit && (
                  <button type="button" className="btn-ghost !py-0.5 !px-2 text-[11px]" onClick={test} disabled={testing || busy}>
                    {testing ? '抓取中…' : '测试抓取'}
                  </button>
                )}
              </div>
              <textarea className="textarea w-full !min-h-[96px] font-mono text-[11.5px] leading-5" value={configText}
                onChange={e => setConfigText(e.target.value)} placeholder={configPlaceholder} spellCheck={false} />
              {testResult && (
                <div className="mt-2 rounded-lg px-3 py-2 text-[11.5px] leading-relaxed"
                  style={testResult.ok
                    ? { background: 'rgba(var(--status-success-bg),0.08)', border: '1px solid rgba(var(--status-success-bg),0.3)', color: 'rgb(var(--ink-600))' }
                    : { background: 'rgba(var(--status-error-bg),0.08)', border: '1px solid rgba(var(--status-error-bg),0.3)', color: 'rgb(var(--status-error-fg))' }}>
                  {testResult.ok ? (
                    <>
                      <span className="font-medium" style={{ color: 'rgb(var(--status-success-fg))' }}>抓取 {testResult.count} 条</span>
                      <span className="text-ink-500"> · 耗时 {testResult.elapsed_ms}ms</span>
                      {testResult.samples?.length > 0 && (
                        <div className="mt-1 space-y-0.5 text-ink-600">
                          {testResult.samples.slice(0, 3).map((s, i) => <div key={i} className="truncate">· {s}</div>)}
                        </div>
                      )}
                    </>
                  ) : (testResult.error || '抓取失败')}
                </div>
              )}
            </div>
            <div>
              <label className="block text-[12px] font-medium text-white mb-1.5">请求头 JSON <span className="text-ink-500 font-normal">选填，如自定义 UA / Referer</span></label>
              <textarea className="textarea w-full !min-h-[64px] font-mono text-[11.5px] leading-5" value={headersText}
                onChange={e => setHeadersText(e.target.value)} placeholder='{ "User-Agent": "Mozilla/5.0" }' spellCheck={false} />
            </div>

            {error && (
              <div className="rounded-lg px-3 py-2 text-[12px]"
                style={{ background: 'rgba(var(--status-error-bg),0.1)', border: '1px solid rgba(var(--status-error-bg),0.3)', color: 'rgb(var(--status-error-fg))' }}>
                {error}
              </div>
            )}
          </div>

          {/* 底部操作栏 */}
          <div className="shrink-0 px-5 py-3 flex items-center justify-between gap-3"
            style={{ borderTop: '1px solid rgb(var(--ink-300))', background: 'rgb(var(--ink-50))' }}>
            {isEdit ? (
              <button type="button" className="btn-outline !py-1.5 !px-2.5 text-[12px]"
                style={{ color: 'rgb(var(--status-error-fg))', borderColor: 'rgba(var(--status-error-bg),0.4)' }}
                onClick={() => setConfirmDel(true)} disabled={busy}>删除来源</button>
            ) : <span className="text-[10.5px] text-ink-500">配置 JSON 校验失败会阻止保存</span>}
            <div className="flex items-center gap-2 ml-auto">
              <button type="button" className="btn-ghost" disabled={busy} onClick={onClose}>取消</button>
              <button type="button" className="btn-primary" disabled={busy} onClick={save}>
                {busy ? '保存中…' : isEdit ? '保存来源' : '新增来源'}
              </button>
            </div>
          </div>
        </div>
      </div>,
        document.body
      )}

      <ConfirmDialog open={confirmDel} title="删除来源"
        desc={`确定删除「${String(source?.name || '')}」？该来源将不再参与采集；已入库的灵感证据不受影响。`}
        confirmText="删除" danger onConfirm={doDelete} onCancel={() => setConfirmDel(false)} />
    </>
  );
}

/* ============================ Tab 3：运行记录 ============================ */
function runElapsedMs(run: Record<string, any>): number | null {
  const s = parseTime(run?.started_at).getTime();
  const f = parseTime(run?.finished_at).getTime();
  if (!Number.isFinite(s) || !Number.isFinite(f)) return null;
  return Math.max(0, f - s);
}

function RunsTab({ reloadSignal, push }: {
  reloadSignal: number; push: (t: Toast['type'], title: string, desc?: string) => void;
}) {
  const [page, setPage] = useState(1);
  const [data, setData] = useState<{ items: Record<string, any>[]; total: number } | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [selected, setSelected] = useState<Record<string, any> | null>(null);

  const load = useCallback(async () => {
    setLoading(true); setError('');
    try {
      const d = await api.inspirationRuns(page, 20);
      const items = Array.isArray(d) ? d : (d?.items || []);
      setData({ items, total: Number(d?.total ?? items.length) });
    } catch (e) {
      setError(errMsg(e));
    } finally { setLoading(false); }
  }, [page]);

  useEffect(() => { load(); }, [load, reloadSignal]);

  const items = data?.items || [];
  const total = data?.total ?? 0;
  const totalPages = Math.max(1, Math.ceil(total / 20));

  return (
    <>
      <div className="glass-panel !p-0 overflow-hidden">
        {loading && items.length === 0 ? (
          <div className="p-6 space-y-3">{[1, 2, 3, 4, 5].map(i => <div key={i} className="skeleton h-10 w-full" />)}</div>
        ) : error ? (
          <div className="p-8 text-center">
            <div className="text-[13px] text-ink-700">运行记录加载失败</div>
            <div className="text-[12px] text-ink-500 mt-1 break-words">{error}</div>
            <button className="btn-ghost mt-3" onClick={load}>重试</button>
          </div>
        ) : items.length === 0 ? (
          <div className="py-14 text-center">
            <div className="text-[13px] text-ink-500">还没有运行记录，点击「立即生成」产生第一条</div>
          </div>
        ) : (
          <>
            <div className="overflow-x-auto">
              <table className="w-full text-[13px]">
                <thead>
                  <tr className="text-left text-ink-500 border-b border-ink-300/70">
                    <th className="px-4 py-2.5 font-medium">时间</th>
                    <th className="px-4 py-2.5 font-medium w-[88px]">触发方式</th>
                    <th className="px-4 py-2.5 font-medium w-[96px]">状态</th>
                    <th className="px-4 py-2.5 font-medium w-[88px]">阶段</th>
                    <th className="px-4 py-2.5 font-medium w-[88px] hidden sm:table-cell">耗时</th>
                    <th className="px-4 py-2.5 font-medium w-[88px] hidden sm:table-cell">信号数</th>
                    <th className="px-4 py-2.5 font-medium">结果</th>
                  </tr>
                </thead>
                <tbody>
                  {items.map(r => {
                    const ms = runElapsedMs(r);
                    const running = r.status === 'running';
                    const signals = r.signals_after_dedupe ?? r.signals_fetched;
                    return (
                      <tr key={r.id ?? r.run_id} tabIndex={0}
                        onClick={() => setSelected(r)}
                        onKeyDown={e => { if (e.key === 'Enter') setSelected(r); }}
                        className="border-b border-ink-300/40 hover:bg-ink-200/40 transition-colors cursor-pointer">
                        <td className="px-4 py-3 text-ink-600 whitespace-nowrap tabular-nums">
                          {r.started_at ? formatDateTime(r.started_at) : (r.created_at ? formatDateTime(r.created_at) : '—')}
                        </td>
                        <td className="px-4 py-3 text-ink-600 whitespace-nowrap">{triggerLabel(r.trigger)}</td>
                        <td className="px-4 py-3"><RunStatusBadge status={r.status} /></td>
                        <td className="px-4 py-3 text-ink-600 whitespace-nowrap">{stageLabel(r.stage)}</td>
                        <td className="px-4 py-3 text-ink-600 tabular-nums hidden sm:table-cell">
                          {running ? '进行中' : fmtElapsed(ms)}
                        </td>
                        <td className="px-4 py-3 text-ink-600 tabular-nums hidden sm:table-cell"
                          title={`抓取 ${r.signals_fetched ?? 0} · 去重后 ${r.signals_after_dedupe ?? 0}`}>
                          {signals ?? '—'}
                        </td>
                        <td className="px-4 py-3 min-w-0">
                          {r.status === 'success' && r.item_id ? (
                            <button className="btn-ghost !py-1 !px-2 text-[11px]"
                              onClick={e => { e.stopPropagation(); goto(`#/inspiration/${r.item_id}`); }}>查看灵感</button>
                          ) : r.status === 'failed' ? (
                            <span className="text-[12px] truncate inline-block max-w-[200px] block"
                              style={{ color: 'rgb(var(--status-error-fg))' }} title={String(r.error || '')}>
                              {r.error || '运行失败'}
                            </span>
                          ) : r.status === 'skipped' ? (
                            <span className="text-[12px] truncate inline-block max-w-[220px] block text-ink-500"
                              title={String(r.error || '')}>
                              {r.error || '无新增'}
                            </span>
                          ) : running ? (
                            <span className="text-[12px] text-ink-500 tabular-nums">{Math.max(0, Math.min(100, Number(r.progress ?? 0)))}%</span>
                          ) : '—'}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
            <div className="px-4 py-2.5 flex items-center justify-between gap-3 border-t border-ink-300/70">
              <div className="text-[11px] text-ink-500 tabular-nums">共 {total.toLocaleString()} 条 · 第 {page} / {totalPages} 页</div>
              <div className="flex items-center gap-2">
                <button className="btn-ghost !py-1 !px-2.5 text-[11.5px]" disabled={page <= 1} onClick={() => setPage(p => Math.max(1, p - 1))}>上一页</button>
                <button className="btn-ghost !py-1 !px-2.5 text-[11.5px]" disabled={page >= totalPages} onClick={() => setPage(p => p + 1)}>下一页</button>
              </div>
            </div>
          </>
        )}
      </div>

      {selected && (
        <RunDialog run={selected} onClose={() => setSelected(null)} push={push}
          onRetried={() => { setSelected(null); load(); }} />
      )}
    </>
  );
}

/* -------- 运行详情弹窗（§5.6） -------- */
function RunDialog({ run, onClose, push, onRetried }: {
  run: Record<string, any>;
  onClose: () => void;
  push: (t: Toast['type'], title: string, desc?: string) => void;
  onRetried: () => void;
}) {
  const [detail, setDetail] = useState<Record<string, any> | null>(null);
  const [retrying, setRetrying] = useState(false);
  const [confirmRetry, setConfirmRetry] = useState(false);

  useEffect(() => {
    let alive = true;
    const id = String(run.id ?? run.run_id ?? '');
    api.inspirationRunGet(id)
      .then(d => { if (alive) setDetail(d); })
      .catch(() => { /* 详情拉取失败时仍展示列表行已有信息 */ });
    return () => { alive = false; };
  }, [run]);

  const merged = { ...run, ...(detail || {}) };
  const failed = merged.status === 'failed';
  const success = merged.status === 'success';
  const skipped = merged.status === 'skipped';
  const ms = runElapsedMs(merged);
  const progress = Math.max(0, Math.min(100, Number(merged.progress ?? 0)));

  // 阶段耗时：容忍 {collect:{elapsed_ms}} / {collect:123} 两种形态
  const timings: { stage: string; ms: number | null }[] = (Object.keys(STAGE_LABEL) as string[])
    .filter(k => k !== 'done' && k !== 'failed' && k !== 'skipped')
    .map(k => {
      const v = (merged.stage_timings || merged.timings || {})[k];
      const t = typeof v === 'number' ? v : Number(v?.elapsed_ms ?? v?.duration_ms);
      return { stage: k, ms: Number.isFinite(t) ? t : null };
    });
  const hasTimings = timings.some(t => t.ms != null);

  const logText: string = Array.isArray(merged.log_tail)
    ? (merged.log_tail as string[]).join('\n')
    : String(merged.log_tail || '');

  const copyLog = async () => {
    try {
      await navigator.clipboard.writeText(logText);
      push('success', '日志已复制');
    } catch { push('error', '复制失败', '浏览器未授权剪贴板访问'); }
  };

  const doRetry = async () => {
    setRetrying(true);
    try {
      await api.inspirationRunRetry(String(merged.id ?? merged.run_id ?? ''));
      push('success', '已开始重试', '运行将原地重跑，可稍后刷新查看结果');
      setConfirmRetry(false);
      onRetried();
    } catch (e: any) {
      push('error', '重试失败', errMsg(e));
    } finally { setRetrying(false); }
  };

  const infoRow = (label: string, value: React.ReactNode) => (
    <div className="flex items-start gap-3 py-1.5">
      <span className="text-[11px] text-ink-500 w-[72px] shrink-0 pt-0.5">{label}</span>
      <span className="text-[12.5px] text-ink-700 min-w-0 break-words">{value}</span>
    </div>
  );

  // portal 挂 body：design-language §3.7 硬规则（父级动画 transform 会让 fixed 相对容器定位）
  if (typeof document === 'undefined') return null;
  return (
    <>
      {createPortal(
        <div className="fixed inset-0 z-[70] grid place-items-center p-4" style={{ background: 'rgba(0,0,0,0.72)' }}
          onMouseDown={onClose}>
        <div className="bg-ink-100 border border-ink-300 w-full max-w-[680px] max-h-[93vh] overflow-hidden flex flex-col animate-scale-in shadow-[0_30px_80px_-20px_rgba(0,0,0,0.9)]"
          style={{ borderRadius: 'var(--radius-md)' }}
          onMouseDown={e => e.stopPropagation()} role="dialog" aria-modal="true" aria-label="运行详情">
          {/* 标题栏 */}
          <div className="relative shrink-0 px-5 py-3.5 flex items-center justify-between gap-3"
            style={{ borderBottom: '1px solid rgb(var(--ink-300))', background: 'rgb(var(--ink-50))' }}>
            <div className="flex items-center gap-2.5 min-w-0">
              <RunStatusBadge status={merged.status} />
              <h3 className="text-[15px] font-semibold text-white truncate">运行详情 · {triggerLabel(merged.trigger)}</h3>
            </div>
            <button type="button" onClick={onClose} aria-label="关闭"
              className="w-7 h-7 grid place-items-center transition-all text-ink-600 hover:text-ink-900 hover:bg-ink-200 shrink-0"
              style={{ borderRadius: 'var(--radius-xs)' }}>
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><line x1="18" y1="6" x2="6" y2="18" /><line x1="6" y1="6" x2="18" y2="18" /></svg>
            </button>
          </div>

          {/* 内容 */}
          <div className="flex-1 min-h-0 overflow-y-auto px-5 py-4 space-y-4">
            <section className="space-y-0.5">
              {infoRow('Run ID', <span className="font-mono text-[11.5px]">{String(merged.id ?? merged.run_id ?? '—')}</span>)}
              {infoRow('触发方式', triggerLabel(merged.trigger))}
              {infoRow('开始时间', merged.started_at ? formatDateTime(merged.started_at) : '—')}
              {infoRow('结束时间', merged.finished_at ? formatDateTime(merged.finished_at) : (merged.status === 'running' ? '进行中' : '—'))}
              {infoRow('耗时', merged.status === 'running' ? '进行中' : fmtElapsed(ms))}
              {infoRow('当前阶段', stageLabel(merged.stage))}
              <div className="flex items-center gap-3 py-2">
                <span className="text-[11px] text-ink-500 w-[72px] shrink-0">进度</span>
                <div className="flex-1 max-w-[240px]"><Bar percent={progress} indeterminate={merged.status === 'running' && progress === 0} /></div>
                <span className="text-[11px] text-ink-600 tabular-nums">{progress}%</span>
              </div>
            </section>

            {/* 统计 */}
            <section className="surface px-3.5 py-3">
              <div className="text-[11px] text-ink-500 mb-2">统计</div>
              <div className="grid grid-cols-3 gap-2">
                {[
                  ['抓取信号数', merged.signals_fetched ?? '—'],
                  ['去重后信号数', merged.signals_after_dedupe ?? '—'],
                ].map(([k, v]) => (
                  <div key={String(k)}>
                    <div className="text-[10.5px] text-ink-500">{String(k)}</div>
                    <div className="text-[15px] text-white tabular-nums mt-0.5">{String(v)}</div>
                  </div>
                ))}
                <div>
                  <div className="text-[10.5px] text-ink-500">生成灵感</div>
                  <div className="text-[13px] mt-0.5">
                    {success && merged.item_id ? (
                      <a className="underline underline-offset-2" style={{ color: 'rgb(var(--brand-300))' }}
                        href={`#/inspiration/${merged.item_id}`}
                        onClick={onClose}>灵感 #{merged.item_id}</a>
                    ) : <span className="text-ink-600">{success ? '—' : (skipped ? '无新增' : '未生成')}</span>}
                  </div>
                </div>
              </div>
            </section>

            {/* 阶段时间线 */}
            {hasTimings && (
              <section>
                <div className="text-[11px] text-ink-500 mb-1.5">阶段耗时</div>
                <div className="space-y-1">
                  {timings.map(t => (
                    <div key={t.stage} className="flex items-center gap-3 text-[12px]">
                      <span className="text-ink-600 w-[52px]">{stageLabel(t.stage)}</span>
                      <div className="flex-1 max-w-[220px]">
                        <Bar percent={t.ms != null && ms ? Math.min(100, t.ms * 100 / ms) : 0} />
                      </div>
                      <span className="text-ink-500 tabular-nums">{fmtElapsed(t.ms)}</span>
                    </div>
                  ))}
                </div>
              </section>
            )}

            {failed && merged.error && (
              <div className="rounded-lg px-3.5 py-2.5 text-[12px]"
                style={{ background: 'rgba(var(--status-error-bg),0.08)', border: '1px solid rgba(var(--status-error-bg),0.3)', color: 'rgb(var(--status-error-fg))' }}>
                {String(merged.error)}
              </div>
            )}

            {skipped && (
              <div className="rounded-lg px-3.5 py-2.5 text-[12px] text-ink-600"
                style={{ background: 'rgba(var(--status-muted-bg),0.10)', border: '1px solid rgba(var(--status-muted-bg),0.3)' }}>
                <span className="text-ink-700 font-medium">今日无新增选题（不是故障）</span>
                {merged.error ? <div className="mt-1 break-words">{String(merged.error)}</div> : null}
                <div className="mt-1 text-ink-500">候选全部被冷却/去重/母题拒收；本次不计连续失败、不会触发熔断。</div>
              </div>
            )}

            {/* 日志尾部 */}
            {logText && (
              <section>
                <div className="flex items-center justify-between gap-2 mb-1.5">
                  <div className="text-[11px] text-ink-500">日志尾部</div>
                  <button className="btn-ghost !py-0.5 !px-2 text-[11px]" onClick={copyLog}>复制日志</button>
                </div>
                <pre className="surface !p-3 max-h-48 overflow-auto font-mono text-[11px] leading-5 text-ink-600 whitespace-pre-wrap break-words"
                  style={{ borderRadius: 'var(--radius-sm)' }}>{logText}</pre>
              </section>
            )}
          </div>

          {/* 底部操作栏 */}
          <div className="shrink-0 px-5 py-3 flex items-center justify-between gap-3"
            style={{ borderTop: '1px solid rgb(var(--ink-300))', background: 'rgb(var(--ink-50))' }}>
            <span className="text-[10.5px] text-ink-500">失败运行可原地重跑（复用原 Run ID 与触发方式）</span>
            <div className="flex items-center gap-2">
              <button type="button" className="btn-ghost" onClick={onClose}>关闭</button>
              {failed && (
                <button type="button" className="btn-primary" disabled={retrying} onClick={() => setConfirmRetry(true)}>
                  {retrying ? '重试中…' : '重试'}
                </button>
              )}
              {success && merged.item_id && (
                <a className="btn-primary" href={`#/inspiration/${merged.item_id}`} onClick={onClose}>查看灵感</a>
              )}
            </div>
          </div>
        </div>
      </div>,
        document.body
      )}

      <ConfirmDialog open={confirmRetry} title="重试本次运行"
        desc="将复用原 Run ID 原地重跑：状态重置为生成中、进度清零。确定重试？"
        confirmText="重试" onConfirm={doRetry} onCancel={() => setConfirmRetry(false)} />
    </>
  );
}
