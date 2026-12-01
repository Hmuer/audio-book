'use client';

import { useCallback, useEffect, useState } from 'react';
import { api, errToLog } from '@/lib/api';

function goto(hash: string) {
  if (typeof window !== 'undefined') window.location.hash = hash;
}

function Badge({ text, tone }: { text: string; tone?: string }) {
  const color =
    tone === 'ok' ? 'rgb(var(--status-success-fg))'
      : tone === 'err' ? 'rgb(var(--status-error-fg))'
        : 'rgb(var(--ink-600))';
  return (
    <span className="inline-flex items-center h-5 px-2 text-[11px] font-medium border"
      style={{ borderRadius: 'var(--radius-xs)', color, borderColor: 'rgb(var(--ink-300))', background: 'rgb(var(--ink-100))' }}>
      {text}
    </span>
  );
}

function statusTone(s: string): string {
  if (s === 'ready' || s === 'success') return 'ok';
  if (s === 'failed' || s === 'blocked') return 'err';
  return '';
}

export default function NovelPage({ jobId }: { jobId?: string }) {
  return jobId ? <NovelStudio jobId={jobId} /> : <NovelList />;
}

// ---------------------------------------------------------------------------
function NovelList() {
  const [items, setItems] = useState<any[]>([]);
  const [loading, setLoading] = useState(true);
  const [open, setOpen] = useState(false);
  const [theme, setTheme] = useState('');
  const [genre, setGenre] = useState('玄幻');
  const [target, setTarget] = useState(10);
  const [words, setWords] = useState(2500);
  const [mode, setMode] = useState('collab');
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState('');

  const load = useCallback(async () => {
    try {
      const d = await api.novelList();
      setItems(d.items || []);
    } catch (e) {
      setErr(String((errToLog(e) as any)?.message || e));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { load(); const id = setInterval(load, 8000); return () => clearInterval(id); }, [load]);

  const submit = async () => {
    if (!theme.trim()) { setErr('请填写主题'); return; }
    setBusy(true); setErr('');
    try {
      const job = await api.novelCreate({
        theme, genre, audience: 'general', target_chapters: target,
        words_per_chapter: words, mode, goal: 'audiobook',
      });
      goto(`#/novel/${job.job_id}`);
    } catch (e) {
      setErr(String((errToLog(e) as any)?.message || e));
    } finally { setBusy(false); }
  };

  return (
    <div>
      <div className="flex items-center justify-between mb-4">
        <div>
          <h1 className="text-xl font-semibold text-white">AI 小说创作</h1>
          <p className="text-sm text-ink-500 mt-1">从一句主题出发，分阶段产出中文小说，定稿可一键转有声书。</p>
        </div>
        <button className="btn-primary" onClick={() => setOpen(o => !o)}>{open ? '收起' : '新建创作'}</button>
      </div>

      {err && <div className="mb-3 text-[12px]" style={{ color: 'rgb(var(--status-error-fg))' }}>{err}</div>}

      {open && (
        <div className="mb-5 p-4 border border-ink-300/70" style={{ borderRadius: 'var(--radius-md)', background: 'rgb(var(--ink-100))' }}>
          <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
            <label className="text-[12px] text-ink-600">主题（一句话）
              <input className="mt-1 w-full h-9 px-2 bg-ink-50 border border-ink-300/70 text-ink-900"
                style={{ borderRadius: 'var(--radius-xs)' }} value={theme} onChange={e => setTheme(e.target.value)} placeholder="例：少年被逐出宗门后觉醒隐藏血脉" />
            </label>
            <label className="text-[12px] text-ink-600">题材
              <input className="mt-1 w-full h-9 px-2 bg-ink-50 border border-ink-300/70 text-ink-900"
                style={{ borderRadius: 'var(--radius-xs)' }} value={genre} onChange={e => setGenre(e.target.value)} placeholder="玄幻 / 都市 / 悬疑" />
            </label>
            <label className="text-[12px] text-ink-600">目标章数
              <input type="number" className="mt-1 w-full h-9 px-2 bg-ink-50 border border-ink-300/70 text-ink-900"
                style={{ borderRadius: 'var(--radius-xs)' }} value={target} onChange={e => setTarget(Number(e.target.value) || 1)} />
            </label>
            <label className="text-[12px] text-ink-600">每章字数
              <input type="number" className="mt-1 w-full h-9 px-2 bg-ink-50 border border-ink-300/70 text-ink-900"
                style={{ borderRadius: 'var(--radius-xs)' }} value={words} onChange={e => setWords(Number(e.target.value) || 2500)} />
            </label>
            <label className="text-[12px] text-ink-600">模式
              <select className="mt-1 w-full h-9 px-2 bg-ink-50 border border-ink-300/70 text-ink-900"
                style={{ borderRadius: 'var(--radius-xs)' }} value={mode} onChange={e => setMode(e.target.value)}>
                <option value="collab">人机协作（逐阶段确认）</option>
                <option value="batch">批量自动</option>
              </select>
            </label>
          </div>
          <div className="mt-3 flex items-center gap-3">
            <button className="btn-primary" disabled={busy} onClick={submit}>{busy ? '创建中…' : '创建'}</button>
            <span className="text-[11px] text-ink-500">P0 会先完成「立意→圣经→角色→大纲」，逐章写作可在工作台触发。</span>
          </div>
        </div>
      )}

      {loading ? <div className="text-sm text-ink-500">加载中…</div> : items.length === 0 ? (
        <div className="text-sm text-ink-500 py-10 text-center">还没有创作任务，点击「新建创作」开始。</div>
      ) : (
        <div className="border border-ink-300/70 overflow-hidden" style={{ borderRadius: 'var(--radius-md)' }}>
          <table className="w-full text-[13px]">
            <thead>
              <tr className="text-left text-ink-500 border-b border-ink-300/70">
                <th className="px-3 py-2 font-medium">标题</th>
                <th className="px-3 py-2 font-medium">阶段</th>
                <th className="px-3 py-2 font-medium">状态</th>
                <th className="px-3 py-2 font-medium">章数</th>
                <th className="px-3 py-2 font-medium">成本(元)</th>
                <th className="px-3 py-2 font-medium"></th>
              </tr>
            </thead>
            <tbody>
              {items.map((j) => (
                <tr key={j.job_id} className="border-b border-ink-300/40 hover:bg-ink-200/40">
                  <td className="px-3 py-2 text-white">{j.title || '(未命名)'}</td>
                  <td className="px-3 py-2 text-ink-600">{j.stage}</td>
                  <td className="px-3 py-2"><Badge text={j.status} tone={statusTone(j.status)} /></td>
                  <td className="px-3 py-2 text-ink-600">{j.target_chapters || '-'}</td>
                  <td className="px-3 py-2 text-ink-600 tabular-nums">{j.cost_cny ?? 0}</td>
                  <td className="px-3 py-2 text-right">
                    <a href={`#/novel/${j.job_id}`} className="text-[12px]" style={{ color: 'rgb(var(--brand-400))' }}>打开工作台 →</a>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
function NovelStudio({ jobId }: { jobId: string }) {
  const [job, setJob] = useState<any>(null);
  const [chapters, setChapters] = useState<any[]>([]);
  const [idx, setIdx] = useState<number | null>(null);
  const [content, setContent] = useState('');
  const [msg, setMsg] = useState('');
  const [err, setErr] = useState('');
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      const j = await api.novelGet(jobId);
      setJob(j);
      const c = await api.novelChapters(jobId);
      setChapters(c.items || []);
    } catch (e) {
      setErr(String((errToLog(e) as any)?.message || e));
    }
  }, [jobId]);

  useEffect(() => { load(); const id = setInterval(load, 5000); return () => clearInterval(id); }, [load]);

  useEffect(() => {
    if (idx == null) return;
    api.novelChapter(jobId, idx)
      .then((d) => setContent(d.content || ''))
      .catch((e) => setErr(String((errToLog(e) as any)?.message || e)));
  }, [idx, jobId]);

  const act = async (stage: string, body?: Record<string, any>) => {
    setBusy(true); setErr(''); setMsg('');
    try {
      const r = await api.novelStage(jobId, stage, body);
      setMsg(`${stage} 已入队（${r.queued}）`);
      setTimeout(load, 800);
    } catch (e) {
      setErr(String((errToLog(e) as any)?.message || e));
    } finally { setBusy(false); }
  };

  const toAudio = async () => {
    setBusy(true); setErr(''); setMsg('');
    try {
      const r = await api.novelToAudiobook(jobId, false);
      setMsg(`已转入有声书项目 ${r.project_id}（状态 ${r.status}）`);
    } catch (e) {
      setErr(String((errToLog(e) as any)?.message || e));
    } finally { setBusy(false); }
  };

  if (!job) return <div className="text-sm text-ink-500">加载中… {err}</div>;

  const stages = [
    ['concept', '① 立意'], ['bible', '② 设定圣经'], ['characters', '③ 角色'],
    ['outline', '④ 分层大纲'], ['freeze', '⑤ 冻结章纲'], ['write', '⑥ 写全部'],
    ['qa', '⑦ 全部质检'], ['finalize', '⑧ 定稿'],
  ] as const;

  return (
    <div>
      <div className="flex items-center justify-between mb-3">
        <div>
          <a href="#/novel" className="text-[12px] text-ink-500">← 返回列表</a>
          <h1 className="text-xl font-semibold text-white mt-1">{job.title || '(未命名)'}</h1>
          <div className="mt-1 flex items-center gap-2 text-[12px] text-ink-500">
            <Badge text={job.stage} />
            <Badge text={job.status} tone={statusTone(job.status)} />
            <span>成本 ¥{job.cost_cny ?? 0} / 预算 ¥{job.budget_cny ?? 0}</span>
            {job.project_id && <span>有声书项目 {String(job.project_id).slice(0, 8)}…</span>}
          </div>
        </div>
        <div className="flex items-center gap-2">
          <a className="btn-secondary" href={api.novelExportUrl(jobId, 'md')}>导出 md</a>
          <a className="btn-secondary" href={api.novelExportUrl(jobId, 'txt')}>导出 txt</a>
          <a className="btn-secondary" href={api.novelExportUrl(jobId, 'epub')}>导出 epub</a>
          <button className="btn-secondary" disabled={busy} onClick={() => act('run_all')}>一键成书</button>
          <button className="btn-primary" disabled={busy} onClick={toAudio}>一键转有声书</button>
        </div>
      </div>

      {err && <div className="mb-2 text-[12px]" style={{ color: 'rgb(var(--status-error-fg))' }}>{err}</div>}
      {msg && <div className="mb-2 text-[12px]" style={{ color: 'rgb(var(--status-success-fg))' }}>{msg}</div>}

      <div className="flex flex-wrap gap-2 mb-4">
        {stages.map(([s, label]) => (
          <button key={s} className="btn-secondary" disabled={busy} onClick={() => act(s)}>{label}</button>
        ))}
        <button className="btn-secondary" disabled={busy} onClick={() => api.novelCancel(jobId).then(load)}>取消</button>
        <button className="btn-secondary" disabled={busy} onClick={() => api.novelPause(jobId).then(load)}>暂停</button>
        <button className="btn-secondary" disabled={busy} onClick={() => api.novelResume(jobId).then(load)}>恢复</button>
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-[280px_1fr] gap-4">
        <div className="border border-ink-300/70 p-2 overflow-y-auto" style={{ borderRadius: 'var(--radius-md)', maxHeight: 560, background: 'rgb(var(--ink-100))' }}>
          <div className="text-[12px] text-ink-500 px-2 py-1">章节（{chapters.length}）</div>
          {chapters.length === 0 && <div className="text-[12px] text-ink-500 px-2 py-2">尚无章节，先执行「写全部」。</div>}
          {chapters.map((c) => (
            <button key={c.chapter_idx} onClick={() => setIdx(c.chapter_idx)}
              className={`w-full text-left px-2 py-1.5 text-[12px] flex items-center justify-between ${idx === c.chapter_idx ? 'bg-brand-600 text-white' : 'text-ink-700 hover:bg-ink-200'}`}
              style={{ borderRadius: 'var(--radius-xs)' }}>
              <span className="truncate">第{c.chapter_idx}章 {c.title || ''}</span>
              <span className="tabular-nums text-[11px] opacity-80">{c.word_count}字</span>
            </button>
          ))}
        </div>
        <div className="border border-ink-300/70 p-3" style={{ borderRadius: 'var(--radius-md)', background: 'rgb(var(--ink-100))', minHeight: 240 }}>
          {idx == null ? <div className="text-[13px] text-ink-500">选择左侧章节查看正文。</div> : (
            <>
              <div className="text-[13px] text-white mb-2">第{idx}章</div>
              <pre className="whitespace-pre-wrap text-[13px] leading-relaxed text-ink-700" style={{ fontFamily: 'inherit' }}>{content || '（空）'}</pre>
            </>
          )}
        </div>
      </div>
    </div>
  );
}
