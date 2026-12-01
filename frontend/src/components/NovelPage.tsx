'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { api, errToLog, downloadAuthed } from '@/lib/api';
import { relativeTime } from '@/lib/time';

/* ============================================================
   AI 小说创作 · 工作台（对齐平台设计体系）
   - 设计：glass-panel / card / btn-* / chip / progress / step-dot
   - 交互：点击即提交 → 实时进度 → 过程日志 → 结果反馈（Toast）
   ============================================================ */

function goto(hash: string) {
  if (typeof window !== 'undefined') window.location.hash = hash;
}
function errMsg(e: unknown): string {
  return String((errToLog(e) as any)?.message || e || '未知错误');
}

const NOVEL_STATUS: Record<string, { label: string; bg: string; color: string; pulse?: boolean }> = {
  draft: { label: '草稿', bg: 'rgba(var(--status-muted-bg),0.12)', color: 'rgb(var(--status-muted-fg))' },
  running: { label: '生成中', bg: 'rgba(var(--status-synth-bg),0.14)', color: 'rgb(var(--status-synth-fg))', pulse: true },
  in_review: { label: '待复核', bg: 'rgba(var(--status-warn-bg),0.14)', color: 'rgb(var(--status-warn-fg))' },
  ready: { label: '已就绪', bg: 'rgba(var(--status-ready-bg),0.12)', color: 'rgb(var(--status-ready-fg))' },
  published: { label: '已发布', bg: 'rgba(var(--status-success-bg),0.12)', color: 'rgb(var(--status-success-fg))' },
  failed: { label: '失败', bg: 'rgba(var(--status-error-bg),0.12)', color: 'rgb(var(--status-error-fg))' },
  blocked: { label: '已熔断', bg: 'rgba(var(--status-error-bg),0.12)', color: 'rgb(var(--status-error-fg))' },
  cancelled: { label: '已取消', bg: 'rgba(var(--status-muted-bg),0.12)', color: 'rgb(var(--status-muted-fg))' },
  paused: { label: '已暂停', bg: 'rgba(var(--status-warn-bg),0.14)', color: 'rgb(var(--status-warn-fg))' },
};

function NovelStatusBadge({ status }: { status: string }) {
  const d = NOVEL_STATUS[status] ?? NOVEL_STATUS.draft;
  return (
    <span className={`chip ${d.pulse ? 'animate-pulse-soft' : ''}`} style={{ background: d.bg, color: d.color }} title={d.label}>
      <span className="badge-dot" style={{ backgroundColor: d.color }} />
      {d.label}
    </span>
  );
}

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

function ConfirmDialog({ open, title, desc, confirmText = '确认', danger, onConfirm, onCancel }: {
  open: boolean; title: string; desc?: string; confirmText?: string; danger?: boolean; onConfirm: () => void; onCancel: () => void;
}) {
  if (!open) return null;
  return (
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
    </div>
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

const FLOW: { key: string; label: string }[] = [
  { key: 'concept', label: '立意' }, { key: 'bible', label: '设定圣经' }, { key: 'characters', label: '角色' },
  { key: 'outline', label: '分卷大纲' }, { key: 'freeze', label: '冻结章纲' }, { key: 'writing', label: '写作' },
  { key: 'qa', label: '质检' }, { key: 'finalize', label: '定稿' },
];
const STAGE_TO_STEP: Record<string, string> = {
  concept: 'concept', bible: 'bible', characters: 'characters', outline: 'outline',
  freeze: 'freeze', writing: 'writing', write: 'writing', qa: 'qa', finalize: 'finalize',
};
const STAGE_LABEL: Record<string, string> = {
  concept: '立意', bible: '设定圣经', characters: '角色', outline: '分卷大纲',
  freeze: '冻结章纲', writing: '写作', write: '写作', qa: '质检', finalize: '定稿',
  run_all: '一键成书', chapter_plan: '章纲',
};
function stageLabel(s?: string) { return s ? (STAGE_LABEL[s] ?? s) : '—'; }

function stepState(key: string, st: any): '' | 'active' | 'done' {
  const steps = st?.steps || {};
  const total = st?.target_chapters || 0;
  const doneMap: Record<string, boolean> = {
    concept: !!steps.concept, bible: !!steps.bible, characters: !!steps.characters,
    outline: !!steps.outline, freeze: !!steps.freeze,
    writing: total > 0 && (steps.writing?.done || 0) >= total,
    qa: total > 0 && (steps.qa?.done || 0) >= total,
    finalize: st?.job?.status === 'ready' || st?.job?.status === 'published',
  };
  if (doneMap[key]) return 'done';
  const activeKey = STAGE_TO_STEP[st?.current_stage] || null;
  if (st?.running && activeKey === key) return 'active';
  if (key === 'writing' && (steps.writing?.done || 0) > 0) return 'active';
  if (key === 'qa' && (steps.qa?.done || 0) > 0) return 'active';
  return '';
}

function StepTimeline({ st }: { st: any }) {
  return (
    <div className="flex items-center gap-0 overflow-x-auto pb-1">
      {FLOW.map((f, i) => {
        const state = stepState(f.key, st);
        return (
          <div key={f.key} className="flex items-center shrink-0">
            <div className="flex flex-col items-center gap-1.5 px-2 min-w-[62px]">
              <div className={`step-dot ${state} ${state === 'active' ? 'animate-pulse-soft' : ''}`}>
                {state === 'done' ? (
                  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="3" strokeLinecap="round" strokeLinejoin="round"><polyline points="20 6 9 17 4 12" /></svg>
                ) : String(i + 1)}
              </div>
              <div className={`text-[10.5px] ${state === 'active' ? 'text-white font-medium' : 'text-ink-500'}`}>{f.label}</div>
            </div>
            {i < FLOW.length - 1 && <div className="w-5 sm:w-8 h-px shrink-0" style={{ background: 'rgb(var(--ink-300))' }} />}
          </div>
        );
      })}
    </div>
  );
}

function fmtDur(sec?: number | null) {
  if (!sec || sec < 0) return '—';
  const m = Math.floor(sec / 60), s = sec % 60;
  if (m >= 60) return `${Math.floor(m / 60)}h${String(m % 60).padStart(2, '0')}m`;
  return `${m}m${String(s).padStart(2, '0')}s`;
}

function RunPanel({ st, log }: { st: any; log: { t: string; msg: string }[] }) {
  if (!st) return <div className="glass-panel p-5"><div className="skeleton h-5 w-40 mb-3" /><div className="skeleton h-2 w-full" /></div>;
  const steps = st.steps || {};
  const total = st.target_chapters || 0;
  let percent = st.job?.progress?.percent;
  if (typeof percent !== 'number') {
    const doneUnits = ['concept', 'bible', 'characters', 'outline', 'freeze'].filter(k => steps[k]).length
      + (steps.writing?.done || 0) + (steps.qa?.done || 0);
    const allUnits = 5 + total * 2;
    percent = allUnits ? Math.round(doneUnits * 100 / allUnits) : 0;
  }
  const running = st.running || st.queued > 0;
  return (
    <div className="glass-panel p-5 sm:p-6">
      <div className="flex items-center justify-between gap-3 flex-wrap mb-3">
        <div className="flex items-center gap-2 min-w-0">
          {st.running ? (
            <span className="inline-flex items-center gap-2 text-[13px] text-white">
              <span className="w-4 h-4 border-2 border-brand-400 border-t-transparent rounded-full animate-spin" />
              正在{stageLabel(st.current_stage)}
              {st.current_chapter ? <span className="text-ink-500">· 第 {st.current_chapter} 章</span> : null}
            </span>
          ) : st.queued > 0 ? (
            <span className="inline-flex items-center gap-2 text-[13px] text-ink-700 animate-pulse-soft">
              <span className="badge-dot" style={{ background: 'rgb(var(--status-info-fg))' }} />排队中（{st.queued}）
            </span>
          ) : (
            <span className="inline-flex items-center gap-2 text-[13px] text-white">
              {st.job?.status === 'ready' || st.job?.status === 'published'
                ? <><svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="rgb(var(--status-success-fg))" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round"><polyline points="20 6 9 17 4 12" /></svg>已完成</>
                : <><NovelStatusBadge status={st.job?.status || 'draft'} /><span className="text-ink-500">{stageLabel(st.current_stage)}</span></>}
            </span>
          )}
        </div>
        <div className="text-[11px] text-ink-500 tabular-nums">
          成本 ¥{st.cost_cny ?? 0} / 预算 ¥{st.budget_cny ?? 0} · 已用时 {fmtDur(st.elapsed_seconds)}
        </div>
      </div>

      <div className="flex items-center gap-3 mb-4">
        <div className="flex-1"><Bar percent={percent} indeterminate={running && percent === 0} /></div>
        <div className="text-[11px] text-ink-600 tabular-nums w-10 text-right">{Math.round(percent)}%</div>
      </div>

      <StepTimeline st={st} />

      {!running && (
        <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 mt-4">
          {[
            ['完成章节', `${steps.writing?.done || 0} / ${total || '—'}`],
            ['质检通过', `${st.pass_count || 0} / ${total || '—'}`],
            ['平均质量分', st.avg_score != null ? String(st.avg_score) : '—'],
            ['累计成本', `¥${st.cost_cny ?? 0}`],
          ].map(([k, v]) => (
            <div key={String(k)} className="surface px-3 py-2">
              <div className="text-[10.5px] text-ink-500">{k}</div>
              <div className="text-[15px] text-white tabular-nums mt-0.5">{String(v)}</div>
            </div>
          ))}
        </div>
      )}

      {st.error && (
        <div className="mt-3 rounded-lg px-3.5 py-2.5 text-[12px] flex items-start gap-2"
          style={{ background: 'rgba(var(--status-error-bg),0.08)', border: '1px solid rgba(var(--status-error-bg),0.28)', color: 'rgb(var(--status-error-fg))' }}>
          <span className="mt-1 w-1.5 h-1.5 rounded-full shrink-0" style={{ background: 'rgb(var(--status-error-fg))' }} />{st.error}
        </div>
      )}
      {!running && st.job?.status === 'in_review' && !st.error && (
        <div className="mt-3 rounded-lg px-3.5 py-2.5 text-[12px] flex items-start gap-2"
          style={{ background: 'rgba(var(--status-warn-bg),0.10)', border: '1px solid rgba(var(--status-warn-bg),0.28)', color: 'rgb(var(--status-warn-fg))' }}>
          <span className="mt-1 w-1.5 h-1.5 rounded-full shrink-0" style={{ background: 'rgb(var(--status-warn-fg))' }} />定稿已拦截：存在未通过质检的章节，请在「章节/质检」处理后再定稿。
        </div>
      )}

      {log.length > 0 && (
        <details className="mt-4" open={running}>
          <summary className="text-[11px] text-ink-500 cursor-pointer select-none">过程日志（{log.length}）</summary>
          <div className="mt-2 max-h-32 overflow-y-auto text-[11.5px] space-y-1">
            {[...log].reverse().map((e, i) => (
              <div key={i} className="flex gap-2 text-ink-600">
                <span className="text-ink-500 tabular-nums shrink-0">{e.t}</span><span className="min-w-0 break-words">{e.msg}</span>
              </div>
            ))}
          </div>
        </details>
      )}
    </div>
  );
}

export default function NovelPage({ jobId }: { jobId?: string }) {
  return jobId ? <NovelStudio jobId={jobId} /> : <NovelList />;
}

// ============================ 列表页 ============================
function NovelList() {
  const { push, view } = useToasts();
  const [items, setItems] = useState<any[]>([]);
  const [stats, setStats] = useState<any>(null);
  const [loading, setLoading] = useState(true);
  const [open, setOpen] = useState(false);
  const [tab, setTab] = useState<'single' | 'batch'>('single');
  const [theme, setTheme] = useState('');
  const [genre, setGenre] = useState('玄幻');
  const [audience, setAudience] = useState('male');
  const [target, setTarget] = useState(20);
  const [words, setWords] = useState(2500);
  const [batchThemes, setBatchThemes] = useState('');
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      const [d, s] = await Promise.all([api.novelList(), api.novelStats()]);
      setItems(d.items || []); setStats(s);
    } catch (e) { push('error', '加载失败', errMsg(e)); }
    finally { setLoading(false); }
  }, [push]);
  useEffect(() => { load(); const id = setInterval(load, 8000); return () => clearInterval(id); }, [load]);

  const createSingle = async () => {
    if (!theme.trim()) { push('info', '请填写主题'); return; }
    setBusy(true);
    try {
      const job = await api.novelCreate({ theme, genre, audience, target_chapters: target, words_per_chapter: words, mode: 'collab', goal: 'audiobook' });
      push('success', '创作任务已创建', '已进入工作台，可点击「一键成书」自动生成');
      goto(`#/novel/${job.job_id}`);
    } catch (e) { push('error', '创建失败', errMsg(e)); } finally { setBusy(false); }
  };
  const createBatch = async () => {
    const themes = batchThemes.split('\n').map(t => t.trim()).filter(Boolean);
    if (!themes.length) { push('info', '请每行填写一个主题'); return; }
    setBusy(true);
    try {
      const r = await api.novelBatch({ themes, genre, audience, target_chapters: target, words_per_chapter: words });
      push('success', `已创建 ${r.count} 个批量任务`, '将按队列顺序自动生成，可在列表查看进度');
      setBatchThemes(''); setOpen(false); load();
    } catch (e) { push('error', '批量创建失败', errMsg(e)); } finally { setBusy(false); }
  };

  const toneFg: Record<string, string> = {
    brand: 'rgb(var(--brand-300))', ok: 'rgb(var(--status-success-fg))',
    warn: 'rgb(var(--status-warn-fg))', cold: 'rgb(var(--status-info-fg))',
  };
  const statCards = stats ? [
    { k: '任务总数', v: stats.total, tone: 'brand' },
    { k: '已就绪', v: stats.by_status?.ready || 0, tone: 'ok' },
    { k: '进行中', v: (stats.by_status?.running || 0) + (stats.by_status?.draft || 0) + (stats.by_status?.in_review || 0), tone: 'warn' },
    { k: '累计成本', v: `¥${stats.total_cost_cny ?? 0}`, tone: 'cold' },
  ] : [];

  return (
    <div className="space-y-5">
      {view}
      <div className="flex items-start justify-between gap-3 flex-wrap">
        <div>
          <h1 className="headline text-xl sm:text-2xl">AI 小说创作</h1>
          <p className="text-sm text-ink-500 mt-1">主题 → 分阶段创作 → 质检返修 → 成书 / 有声书。每一步都有进度与结果。</p>
        </div>
        <button className="btn-primary" onClick={() => setOpen(v => !v)}>{open ? '收起' : '＋ 新建创作'}</button>
      </div>

      <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
        {(loading ? [{}, {}, {}, {}] : statCards).map((c: any, i) => (
          <div key={i} className="glass-panel !p-4">
            {loading ? <><div className="skeleton h-3 w-16 mb-2" /><div className="skeleton h-6 w-10" /></> : (
              <>
                <div className="text-[11px] text-ink-500">{c.k}</div>
                <div className="text-[22px] font-semibold mt-1 tabular-nums" style={{ color: toneFg[c.tone] }}>{String(c.v)}</div>
              </>
            )}
          </div>
        ))}
      </div>

      {open && (
        <div className="glass-panel p-5 animate-fade-in">
          <div className="flex items-center gap-1 mb-4 p-1 w-fit" style={{ background: 'rgb(var(--ink-200))', borderRadius: 'var(--radius-sm)' }}>
            {(['single', 'batch'] as const).map(t => (
              <button key={t} onClick={() => setTab(t)} className={`tab-indicator ${tab === t ? 'text-white' : 'text-ink-500'}`}
                style={tab === t ? { background: 'rgb(var(--brand-600))' } : undefined}>{t === 'single' ? '单本创作' : '批量创作'}</button>
            ))}
          </div>
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <div className="md:col-span-2">
              {tab === 'single' ? (
                <label className="block"><span className="text-[12px] text-ink-600">主题（一句话概括故事内核）</span>
                  <input className="input mt-1.5" value={theme} onChange={e => setTheme(e.target.value)} placeholder="例：少年被逐出宗门后觉醒隐藏血脉，踏上复仇与守护之路" /></label>
              ) : (
                <label className="block"><span className="text-[12px] text-ink-600">批量主题（每行一个，最多 50）</span>
                  <textarea className="textarea mt-1.5" value={batchThemes} onChange={e => setBatchThemes(e.target.value)} placeholder={'少年觉醒血脉复仇\n都市程序员获得时间回溯\n末世幸存者重建家园'} /></label>
              )}
            </div>
            <label className="block"><span className="text-[12px] text-ink-600">题材</span>
              <input className="input mt-1.5" value={genre} onChange={e => setGenre(e.target.value)} /></label>
            <label className="block"><span className="text-[12px] text-ink-600">受众</span>
              <select className="input mt-1.5" value={audience} onChange={e => setAudience(e.target.value)}>
                <option value="male">男频</option><option value="female">女频</option><option value="general">通用</option>
              </select></label>
            <label className="block"><span className="text-[12px] text-ink-600">目标章数</span>
              <input type="number" className="input mt-1.5" value={target} onChange={e => setTarget(Number(e.target.value) || 1)} /></label>
            <label className="block"><span className="text-[12px] text-ink-600">每章字数</span>
              <input type="number" className="input mt-1.5" value={words} onChange={e => setWords(Number(e.target.value) || 2500)} /></label>
          </div>
          <div className="mt-4 flex justify-end">
            <button className="btn-primary" disabled={busy} onClick={tab === 'single' ? createSingle : createBatch}>
              {busy ? '提交中…' : (tab === 'single' ? '创建并进入工作台' : '批量创建并自动生成')}
            </button>
          </div>
        </div>
      )}

      <div className="glass-panel !p-0 overflow-hidden">
        {loading ? (
          <div className="p-6 space-y-3">{[1, 2, 3].map(i => <div key={i} className="skeleton h-10 w-full" />)}</div>
        ) : items.length === 0 ? (
          <div className="py-16 text-center">
            <div className="text-[13px] text-ink-500">还没有创作任务</div>
            <button className="btn-ghost mt-3" onClick={() => setOpen(true)}>＋ 新建第一本</button>
          </div>
        ) : (
          <table className="w-full text-[13px]">
            <thead>
              <tr className="text-left text-ink-500 border-b border-ink-300/70">
                <th className="px-4 py-2.5 font-medium">标题</th>
                <th className="px-4 py-2.5 font-medium">阶段</th>
                <th className="px-4 py-2.5 font-medium">状态</th>
                <th className="px-4 py-2.5 font-medium hidden sm:table-cell">进度</th>
                <th className="px-4 py-2.5 font-medium hidden md:table-cell">成本</th>
                <th className="px-4 py-2.5 font-medium hidden lg:table-cell">更新</th>
                <th className="px-4 py-2.5"></th>
              </tr>
            </thead>
            <tbody>
              {items.map(j => {
                const pct = typeof (j.progress || {}).percent === 'number' ? j.progress.percent : null;
                return (
                  <tr key={j.job_id} className="border-b border-ink-300/40 hover:bg-ink-200/40 transition-colors">
                    <td className="px-4 py-3 text-white truncate max-w-[240px]">{j.title || '(未命名)'}</td>
                    <td className="px-4 py-3 text-ink-600">{stageLabel(j.stage)}</td>
                    <td className="px-4 py-3"><NovelStatusBadge status={j.status} /></td>
                    <td className="px-4 py-3 hidden sm:table-cell">
                      <div className="flex items-center gap-2 w-[120px]">
                        <div className="flex-1"><Bar percent={pct ?? 0} /></div>
                        <span className="text-[11px] text-ink-500 tabular-nums w-8">{pct != null ? `${Math.round(pct)}%` : '—'}</span>
                      </div>
                    </td>
                    <td className="px-4 py-3 text-ink-600 tabular-nums hidden md:table-cell">¥{j.cost_cny ?? 0}</td>
                    <td className="px-4 py-3 text-ink-500 hidden lg:table-cell">{relativeTime(j.updated_at)}</td>
                    <td className="px-4 py-3 text-right"><a href={`#/novel/${j.job_id}`} className="text-[12px] inline-flex items-center gap-1" style={{ color: 'rgb(var(--brand-300))' }}>打开 →</a></td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
}

// ============================ 工作台 ============================
const TABS = [
  { key: 'concept', label: '立意' }, { key: 'bible', label: '设定圣经' }, { key: 'characters', label: '角色' },
  { key: 'outline', label: '大纲' }, { key: 'chapters', label: '章节' }, { key: 'qa', label: '质检' },
] as const;
type TabKey = typeof TABS[number]['key'];

function NovelStudio({ jobId }: { jobId: string }) {
  const { push, view } = useToasts();
  const [st, setSt] = useState<any>(null);
  const [payload, setPayload] = useState<any>(null);
  const [tab, setTab] = useState<TabKey>('chapters');
  const [busy, setBusy] = useState(false);
  const [log, setLog] = useState<{ t: string; msg: string }[]>([]);
  const prevRef = useRef<any>(null);
  const [dlg, setDlg] = useState<{ open: boolean; title: string; desc?: string; danger?: boolean; onConfirm: () => void }>({ open: false, title: '', onConfirm: () => {} });

  const [bible, setBible] = useState(''); const [chars, setChars] = useState(''); const [outline, setOutline] = useState('');
  const dirty = useRef({ bible: false, chars: false, outline: false });
  const [idx, setIdx] = useState<number | null>(null);
  const [content, setContent] = useState(''); const [loadedContent, setLoadedContent] = useState('');
  const [version, setVersion] = useState<number | null>(null);
  const [chapterQa, setChapterQa] = useState<any>(null);
  const [versions, setVersions] = useState<any[]>([]);

  const pushLog = useCallback((msg: string) => {
    const t = new Date().toLocaleTimeString('zh-CN', { hour12: false });
    setLog(l => [...l.slice(-19), { t, msg }]);
  }, []);

  const loadDetail = useCallback(async () => {
    try {
      const d = await api.novelStatus(jobId);
      setSt(d);
      const prev = prevRef.current;
      if (prev) {
        if (!prev.running && d.running) pushLog(`开始处理：${stageLabel(d.current_stage)}`);
        if (prev.current_stage !== d.current_stage && d.running) pushLog(`进入阶段：${stageLabel(d.current_stage)}`);
        if ((prev.steps?.writing?.done || 0) !== (d.steps?.writing?.done || 0)) pushLog(`已完成 ${d.steps?.writing?.done || 0} 章`);
        if (prev.job?.status !== d.job?.status) pushLog(`任务状态：${d.job?.status}`);
      }
      prevRef.current = d;
    } catch (e) { /* 静默 */ }
  }, [jobId, pushLog]);

  useEffect(() => { loadDetail(); const id = setInterval(loadDetail, 3000); return () => clearInterval(id); }, [loadDetail]);

  const loadPayload = useCallback(async () => {
    try {
      const p = await api.novelPayload(jobId);
      setPayload(p);
      if (!dirty.current.bible) setBible(p.bible ? JSON.stringify(p.bible, null, 2) : '');
      if (!dirty.current.chars) setChars(p.characters ? JSON.stringify(p.characters, null, 2) : '');
      if (!dirty.current.outline) setOutline(p.outline?.chapters ? JSON.stringify(p.outline.chapters, null, 2) : '');
    } catch (e) { /* ignore */ }
  }, [jobId]);

  const stepsSig = st ? JSON.stringify(st.steps) : '';
  useEffect(() => { loadPayload(); }, [stepsSig, loadPayload]);

  const loadChapter = useCallback(async (i: number) => {
    try {
      const d = await api.novelChapter(jobId, i);
      setContent(d.content || ''); setLoadedContent(d.content || '');
      setVersion(d.version); setChapterQa(d.qa);
      const vv = await api.novelChapterVersions(jobId, i);
      setVersions(vv.versions || []);
    } catch (e) { push('error', '读取章节失败', errMsg(e)); }
  }, [jobId, push]);

  const selChapter = st?.chapters?.find((c: any) => c.chapter_idx === idx);
  useEffect(() => {
    if (idx == null && st?.chapters?.length) { setIdx(st.chapters[0].chapter_idx); return; }
    if (idx != null) loadChapter(idx);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [idx, selChapter?.version]);

  const doAct = async (stage: string, body?: Record<string, any>, label?: string) => {
    setBusy(true);
    const lb = label || stageLabel(stage);
    pushLog(`已提交：${lb}`);
    push('info', `已提交：${lb}`, '任务已进入队列，下方可查看实时进度');
    try {
      const r = await api.novelStage(jobId, stage, body);
      push('success', `${lb} 已入队`, `排队 ${r.queued} 个步骤`);
      setTimeout(loadDetail, 700);
    } catch (e) { push('error', '提交失败', errMsg(e)); }
    finally { setBusy(false); }
  };
  const runAll = async () => {
    setBusy(true); pushLog('已提交：一键成书'); push('info', '一键成书已启动', '将自动完成全流程，实时进度见下方');
    try { await api.novelRunAll(jobId); setTimeout(loadDetail, 700); }
    catch (e) { push('error', '启动失败', errMsg(e)); } finally { setBusy(false); }
  };
  const toAudio = async () => {
    setBusy(true);
    try { const r = await api.novelToAudiobook(jobId, false); push('success', '已转有声书项目', `项目 ${String(r.project_id).slice(0, 8)}…（${r.status}）`); loadDetail(); }
    catch (e) { push('error', '转有声书失败', errMsg(e)); } finally { setBusy(false); }
  };
  const saveText = async (kind: 'bible' | 'characters' | 'outline') => {
    try {
      if (kind === 'bible') { await api.novelPatchBible(jobId, JSON.parse(bible || '{}')); dirty.current.bible = false; }
      else if (kind === 'characters') { await api.novelPatchCharacters(jobId, JSON.parse(chars || '[]')); dirty.current.chars = false; }
      else { await api.novelPatchOutline(jobId, JSON.parse(outline || '[]')); dirty.current.outline = false; }
      push('success', '已保存'); await loadPayload();
    } catch (e) { push('error', '保存失败（请检查 JSON 格式）', errMsg(e)); }
  };
  const saveChapter = async () => {
    if (idx == null) return;
    try {
      const r = await api.novelPatchChapter(jobId, idx, content, version ?? undefined);
      setVersion(r.version); setLoadedContent(content);
      push('success', `已保存为 v${r.version}`);
      await loadChapter(idx); await loadDetail();
    } catch (e) { push('error', '保存失败', errMsg(e)); }
  };
  const del = () => setDlg({
    open: true, title: '删除该创作任务？', desc: '将删除全部章节、设定、质检与文件，且不可恢复。', danger: true,
    onConfirm: async () => {
      setDlg(d => ({ ...d, open: false }));
      try { await api.novelDelete(jobId); push('success', '已删除'); goto('#/novel'); }
      catch (e) { push('error', '删除失败', errMsg(e)); }
    },
  });
  const doPause = async () => { try { await api.novelPause(jobId); push('success', '已暂停'); loadDetail(); } catch (e) { push('error', '暂停失败', errMsg(e)); } };
  const doResume = async () => { try { await api.novelResume(jobId); push('success', '已恢复'); loadDetail(); } catch (e) { push('error', '恢复失败', errMsg(e)); } };
  const doCancel = async () => { try { await api.novelCancel(jobId); push('success', '已取消'); loadDetail(); } catch (e) { push('error', '取消失败', errMsg(e)); } };
  const exportFmt = async (fmt: string) => {
    try { await downloadAuthed(`/api/novel/jobs/${jobId}/export?format=${fmt}`, `book.${fmt}`); push('success', `已导出 ${fmt}`); }
    catch (e) { push('error', '导出失败', errMsg(e)); }
  };
  const exportPkg = async () => {
    try { await downloadAuthed(`/api/novel/jobs/${jobId}/publish-package`, 'publish_package.zip'); push('success', '已导出上架包'); }
    catch (e) { push('error', '导出失败', errMsg(e)); }
  };
  const loadVersion = async (v: number) => {
    if (idx == null) return;
    try { const d = await api.novelVersion(jobId, idx, v); setContent(d.content || ''); push('info', `已载入 v${v} 到编辑器`, '确认后可「保存修订」生成新版本'); }
    catch (e) { push('error', '读取版本失败', errMsg(e)); }
  };

  if (!st) {
    return <div className="space-y-5"><div className="glass-panel p-6"><div className="skeleton h-6 w-48 mb-3" /><div className="skeleton h-2 w-full" /></div></div>;
  }
  const job = st.job || {};
  const ready = job.status === 'ready' || job.status === 'published';
  const dirtyChapter = content !== loadedContent;

  return (
    <div className="space-y-5">
      {view}
      <ConfirmDialog open={dlg.open} title={dlg.title} desc={dlg.desc} danger={dlg.danger}
        confirmText="删除" onConfirm={dlg.onConfirm} onCancel={() => setDlg(d => ({ ...d, open: false }))} />

      <div className="glass-panel p-5 sm:p-6">
        <div className="flex items-start justify-between gap-4 flex-wrap">
          <div className="min-w-0">
            <a href="#/novel" className="text-[11px] text-ink-500 hover:text-ink-800 inline-flex items-center gap-1">← 返回列表</a>
            <div className="flex items-center gap-2 mt-1.5 flex-wrap">
              <h1 className="headline text-xl sm:text-2xl truncate">{job.title || '(未命名作品)'}</h1>
              <NovelStatusBadge status={job.status} />
              <span className="chip-soft">阶段 · {stageLabel(st.current_stage)}</span>
            </div>
            <div className="text-[11.5px] text-ink-500 mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1">
              <span>目标 {st.target_chapters} 章</span>
              <span>成本 ¥{st.cost_cny} / 预算 ¥{st.budget_cny}</span>
              <span>更新 {relativeTime(job.updated_at)}</span>
              {job.project_id && <span>有声书项目 {String(job.project_id).slice(0, 8)}…</span>}
            </div>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            <button className="btn-primary" disabled={busy} onClick={runAll}>一键成书</button>
            <button className="btn-ghost" disabled={!ready || busy} onClick={toAudio} title={!ready ? '定稿后可转有声书' : ''}>转有声书</button>
          </div>
        </div>
      </div>

      <RunPanel st={st} log={log} />

      <div className="grid lg:grid-cols-[1fr_auto] gap-4">
        <div className="glass-panel p-4">
          <div className="eyebrow mb-2.5">创作流程（可单步执行或一键完成）</div>
          <div className="flex flex-wrap gap-2">
            {([['concept', '① 立意'], ['bible', '② 设定圣经'], ['characters', '③ 角色'], ['outline', '④ 分卷大纲'], ['freeze', '⑤ 冻结章纲']] as const).map(([s, l]) => (
              <button key={s} className="btn-ghost !py-1.5 !px-3 text-[12.5px]" disabled={busy} onClick={() => doAct(s)}>{l}</button>
            ))}
            <button className="btn-ghost !py-1.5 !px-3 text-[12.5px]" disabled={busy} onClick={() => doAct('write', undefined, '写全部章节')}>写全部</button>
            <button className="btn-ghost !py-1.5 !px-3 text-[12.5px]" disabled={busy} onClick={() => doAct('qa', undefined, '全部质检')}>全部质检</button>
            <button className="btn-ghost !py-1.5 !px-3 text-[12.5px]" disabled={busy} onClick={() => doAct('finalize')}>定稿</button>
          </div>
        </div>
        <div className="glass-panel p-4">
          <div className="eyebrow mb-2.5">交付与运维</div>
          <div className="flex flex-wrap gap-2">
            {(['md', 'txt', 'epub', 'docx'] as const).map(f => (
              <button key={f} className="btn-ghost !py-1.5 !px-2.5 text-[12px]" onClick={() => exportFmt(f)}>{f}</button>
            ))}
            <button className="btn-ghost !py-1.5 !px-2.5 text-[12px]" onClick={exportPkg}>上架包</button>
            <span className="w-px self-stretch" style={{ background: 'rgb(var(--ink-300))' }} />
            <button className="btn-ghost !py-1.5 !px-2.5 text-[12px]" onClick={doPause}>暂停</button>
            <button className="btn-ghost !py-1.5 !px-2.5 text-[12px]" onClick={doResume}>恢复</button>
            <button className="btn-ghost !py-1.5 !px-2.5 text-[12px]" onClick={doCancel}>取消</button>
            <button className="btn-outline !py-1.5 !px-2.5 text-[12px]" style={{ color: 'rgb(var(--status-error-fg))', borderColor: 'rgba(var(--status-error-bg),0.4)' }} onClick={del}>删除</button>
          </div>
        </div>
      </div>

      <div className="glass-panel !p-1.5 overflow-x-auto">
        <div className="flex items-center gap-1 py-0.5">
          {TABS.map(t => (
            <button key={t.key} onClick={() => setTab(t.key)}
              className={`tab-indicator ${tab === t.key ? 'text-white' : 'text-ink-500 hover:text-ink-800'}`}
              style={tab === t.key ? { background: 'rgb(var(--brand-600))' } : undefined}>{t.label}</button>
          ))}
        </div>
      </div>

      {tab === 'concept' && (
        <div className="glass-panel p-5">
          {payload?.concept ? (
            <div className="space-y-3 text-[13.5px] text-ink-700">
              <div><span className="text-ink-500 text-[11px] block mb-0.5">书名</span><span className="text-white font-medium text-[15px]">{payload.concept.title}</span></div>
              <div><span className="text-ink-500 text-[11px] block mb-0.5">一句话</span>{payload.concept.premise}</div>
              <div className="flex flex-wrap gap-x-6 gap-y-2">
                <div><span className="text-ink-500 text-[11px] block mb-0.5">题材 / 受众</span>{payload.concept.genre} / {payload.concept.audience}</div>
                <div><span className="text-ink-500 text-[11px] block mb-0.5">卖点</span>{(payload.concept.selling_points || []).join('、')}</div>
              </div>
            </div>
          ) : <Empty text="尚未生成立意，点击上方「① 立意」。" />}
        </div>
      )}
      {tab === 'bible' && <PanelEditor hint="设定圣经 JSON：world / power_system / timeline / factions / glossary" value={bible} onChange={v => { setBible(v); dirty.current.bible = true; }} onSave={() => saveText('bible')} dirty={dirty.current.bible} />}
      {tab === 'characters' && <PanelEditor hint="角色数组 JSON：name / role / personality / goal / arc / knowledge_boundary" value={chars} onChange={v => { setChars(v); dirty.current.chars = true; }} onSave={() => saveText('characters')} dirty={dirty.current.chars} />}
      {tab === 'outline' && <PanelEditor hint="分卷章纲数组 JSON：idx / title / goal / conflict / key_events / hooks / word_target" value={outline} onChange={v => { setOutline(v); dirty.current.outline = true; }} onSave={() => saveText('outline')} dirty={dirty.current.outline} />}

      {tab === 'chapters' && (
        <div className="grid grid-cols-1 lg:grid-cols-[280px_1fr] gap-4">
          <div className="glass-panel !p-2 max-h-[620px] overflow-y-auto">
            <div className="text-[11px] text-ink-500 px-2 py-1.5 flex items-center justify-between">
              <span>章节（{st.chapters?.length || 0}）</span>
              <span>共 {st.chapters?.reduce((a: number, c: any) => a + (c.word_count || 0), 0) || 0} 字</span>
            </div>
            {(!st.chapters || st.chapters.length === 0) && <div className="text-[12px] text-ink-500 px-2 py-3">尚无章节，先「写全部」或「一键成书」。</div>}
            {st.chapters?.map((c: any) => {
              const active = idx === c.chapter_idx;
              return (
                <button key={c.chapter_idx} onClick={() => { if (dirtyChapter && !window.confirm('当前修改未保存，切换章节将丢失，继续？')) return; setIdx(c.chapter_idx); }}
                  className={`w-full text-left px-2.5 py-2 text-[12.5px] flex items-center justify-between gap-2 transition-colors ${active ? 'text-white' : 'text-ink-700 hover:bg-ink-200'}`}
                  style={{ borderRadius: 'var(--radius-sm)', background: active ? 'rgba(var(--brand-600),0.85)' : undefined }}>
                  <span className="truncate">第{c.chapter_idx}章 {c.title || ''}</span>
                  <span className="tabular-nums text-[10.5px] opacity-80 shrink-0">{c.word_count}字</span>
                </button>
              );
            })}
          </div>

          <div className="glass-panel p-4">
            {idx == null ? <Empty text="选择左侧章节查看 / 编辑。" /> : (
              <>
                <div className="flex items-center justify-between gap-3 flex-wrap mb-2.5">
                  <div className="flex items-center gap-2 flex-wrap">
                    <span className="text-[13.5px] text-white">第{idx}章 {selChapter?.title || ''}</span>
                    {version != null && <span className="chip-soft">v{version}</span>}
                    {selChapter && <NovelStatusBadge status={selChapter.status} />}
                    {dirtyChapter && <span className="chip" style={{ background: 'rgba(var(--status-warn-bg),0.14)', color: 'rgb(var(--status-warn-fg))' }}>未保存</span>}
                  </div>
                  <div className="flex items-center gap-2">
                    <button className="btn-ghost !py-1.5 !px-2.5 text-[12px]" disabled={busy} onClick={() => doAct('write', { chapter_idx: idx }, `重生成第${idx}章`)}>重生成</button>
                    <button className="btn-ghost !py-1.5 !px-2.5 text-[12px]" disabled={busy} onClick={() => doAct('qa', { chapter_idx: idx }, `质检第${idx}章`)}>质检本章</button>
                    <button className="btn-primary !py-1.5 !px-3 text-[12px]" onClick={saveChapter} disabled={!dirtyChapter && version != null}>保存修订</button>
                  </div>
                </div>
                {versions.length > 1 && (
                  <div className="flex items-center gap-1.5 mb-2 flex-wrap">
                    <span className="text-[11px] text-ink-500">历史版本</span>
                    {versions.map((v: any) => (
                      <button key={v.version} onClick={() => loadVersion(v.version)} title={`载入 v${v.version}（${v.status}）`}
                        className="chip-soft hover:opacity-80" style={v.version === version ? { borderColor: 'rgba(var(--brand-500),0.6)', color: 'rgb(var(--brand-300))' } : undefined}>v{v.version}</button>
                    ))}
                  </div>
                )}
                <textarea className="textarea w-full !min-h-[440px] text-[13.5px] leading-7" value={content} onChange={e => setContent(e.target.value)} placeholder="章节正文…" />
                <div className="text-[11px] text-ink-500 mt-1.5 tabular-nums">当前 {content.replace(/\s/g, '').length} 字</div>
              </>
            )}
          </div>
        </div>
      )}

      {tab === 'qa' && (
        <div className="glass-panel p-5">
          {idx == null ? <Empty text="先在「章节」选择一章，再查看质检。" /> : !chapterQa ? <Empty text="本章暂无质检结果，可在「章节」点「质检本章」。" /> : (
            <div>
              <div className="flex items-center gap-3 flex-wrap mb-4">
                <span className="text-[13.5px] text-white">第{idx}章 质检</span>
                <NovelStatusBadge status={chapterQa.verdict === 'pass' ? 'ready' : 'in_review'} />
                <span className="text-[12px] text-ink-500">综合分 <b className="text-white tabular-nums text-[14px]">{chapterQa.scores?.overall ?? '-'}</b></span>
              </div>
              <div className="grid grid-cols-2 sm:grid-cols-3 gap-3 mb-4">
                {Object.entries(chapterQa.scores || {}).filter(([k]) => k !== 'overall').map(([k, v]) => {
                  const num = typeof v === 'number' ? v : Number(v) || 0;
                  return (
                    <div key={k} className="surface p-2.5">
                      <div className="flex items-center justify-between text-[11px] text-ink-500 mb-1"><span>{k}</span><span className="tabular-nums">{num}</span></div>
                      <Bar percent={num} />
                    </div>
                  );
                })}
              </div>
              {(chapterQa.issues || []).length > 0 ? (
                <div>
                  <div className="eyebrow mb-2">问题清单</div>
                  <ul className="space-y-1.5">
                    {chapterQa.issues.map((it: any, i: number) => (
                      <li key={i} className="text-[12.5px] flex items-start gap-2 text-ink-700">
                        <span className="chip shrink-0" style={{
                          background: it.severity === 'high' ? 'rgba(var(--status-error-bg),0.12)' : 'rgba(var(--status-warn-bg),0.12)',
                          color: it.severity === 'high' ? 'rgb(var(--status-error-fg))' : 'rgb(var(--status-warn-fg))',
                        }}>{it.severity}</span>
                        <span><b>{it.dimension}</b>：{it.suggestion || it.evidence}</span>
                      </li>
                    ))}
                  </ul>
                </div>
              ) : <div className="text-[12.5px] text-ink-500">无问题，质检通过。</div>}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function Empty({ text }: { text: string }) {
  return (
    <div className="py-14 text-center">
      <div className="inline-flex w-10 h-10 rounded-full items-center justify-center mb-3" style={{ background: 'rgb(var(--ink-200))' }}>
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="rgb(var(--ink-500))" strokeWidth="2" strokeLinecap="round"><path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20" /><path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z" /></svg>
      </div>
      <div className="text-[12.5px] text-ink-500">{text}</div>
    </div>
  );
}

function PanelEditor({ hint, value, onChange, onSave, dirty }: { hint: string; value: string; onChange: (v: string) => void; onSave: () => void; dirty: boolean }) {
  return (
    <div className="glass-panel p-4">
      <div className="flex items-center justify-between gap-3 mb-2.5 flex-wrap">
        <div className="text-[11.5px] text-ink-500 flex items-center gap-2">
          {hint}{dirty && <span className="chip" style={{ background: 'rgba(var(--status-warn-bg),0.14)', color: 'rgb(var(--status-warn-fg))' }}>未保存</span>}
        </div>
        <button className="btn-primary !py-1.5 !px-3 text-[12px]" onClick={onSave}>保存</button>
      </div>
      <textarea className="textarea w-full !min-h-[460px] text-[12.5px] leading-6" style={{ fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace' }}
        value={value} onChange={e => onChange(e.target.value)} />
    </div>
  );
}
