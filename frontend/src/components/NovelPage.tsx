'use client';

import { useCallback, useEffect, useState } from 'react';
import { api, errToLog, downloadAuthed } from '@/lib/api';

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
  if (s === 'ready' || s === 'success' || s === 'final') return 'ok';
  if (s === 'failed' || s === 'blocked' || s === 'needs_human') return 'err';
  return '';
}

function errMsg(e: unknown): string {
  return String((errToLog(e) as any)?.message || e);
}

export default function NovelPage({ jobId }: { jobId?: string }) {
  return jobId ? <NovelStudio jobId={jobId} /> : <NovelList />;
}

// ============================ 列表页 ============================
function NovelList() {
  const [items, setItems] = useState<any[]>([]);
  const [stats, setStats] = useState<any>(null);
  const [loading, setLoading] = useState(true);
  const [tab, setTab] = useState<'single' | 'batch'>('single');
  const [theme, setTheme] = useState('');
  const [genre, setGenre] = useState('玄幻');
  const [target, setTarget] = useState(10);
  const [words, setWords] = useState(2500);
  const [batchThemes, setBatchThemes] = useState('');
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState('');

  const load = useCallback(async () => {
    try {
      const [d, s] = await Promise.all([api.novelList(), api.novelStats()]);
      setItems(d.items || []);
      setStats(s);
    } catch (e) {
      setErr(errMsg(e));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { load(); const id = setInterval(load, 8000); return () => clearInterval(id); }, [load]);

  const createSingle = async () => {
    if (!theme.trim()) { setErr('请填写主题'); return; }
    setBusy(true); setErr('');
    try {
      const job = await api.novelCreate({ theme, genre, target_chapters: target, words_per_chapter: words, mode: 'collab', goal: 'audiobook' });
      goto(`#/novel/${job.job_id}`);
    } catch (e) { setErr(errMsg(e)); } finally { setBusy(false); }
  };

  const createBatch = async () => {
    const themes = batchThemes.split('\n').map(t => t.trim()).filter(Boolean);
    if (themes.length === 0) { setErr('请每行填写一个主题'); return; }
    setBusy(true); setErr('');
    try {
      const r = await api.novelBatch({ themes, genre, target_chapters: target, words_per_chapter: words });
      setBatchThemes('');
      await load();
      alert(`已创建 ${r.count} 个批量任务，将按队列顺序自动生成。`);
    } catch (e) { setErr(errMsg(e)); } finally { setBusy(false); }
  };

  return (
    <div>
      <div className="flex items-center justify-between mb-4">
        <div>
          <h1 className="text-xl font-semibold text-white">AI 小说创作</h1>
          <p className="text-sm text-ink-500 mt-1">从主题到成书再到有声书：分层规划 · 一致性台账 · 质检返修 · 一键交付。</p>
        </div>
      </div>

      {stats && (
        <div className="grid grid-cols-2 md:grid-cols-4 gap-3 mb-4">
          {[
            ['任务总数', stats.total],
            ['已就绪', stats.by_status?.ready || 0],
            ['进行中', (stats.by_status?.running || 0) + (stats.by_status?.draft || 0)],
            ['累计成本(元)', stats.total_cost_cny],
          ].map(([k, v]) => (
            <div key={String(k)} className="p-3 border border-ink-300/70" style={{ borderRadius: 'var(--radius-md)', background: 'rgb(var(--ink-100))' }}>
              <div className="text-[11px] text-ink-500">{k}</div>
              <div className="text-lg font-semibold text-white mt-1 tabular-nums">{String(v)}</div>
            </div>
          ))}
        </div>
      )}

      {err && <div className="mb-3 text-[12px]" style={{ color: 'rgb(var(--status-error-fg))' }}>{err}</div>}

      <div className="mb-5 p-4 border border-ink-300/70" style={{ borderRadius: 'var(--radius-md)', background: 'rgb(var(--ink-100))' }}>
        <div className="flex gap-2 mb-3">
          <button className={tab === 'single' ? 'btn-primary' : 'btn-secondary'} onClick={() => setTab('single')}>单本创作</button>
          <button className={tab === 'batch' ? 'btn-primary' : 'btn-secondary'} onClick={() => setTab('batch')}>批量创作</button>
        </div>
        <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
          {tab === 'single' ? (
            <label className="text-[12px] text-ink-600 md:col-span-2">主题（一句话）
              <input className="mt-1 w-full h-9 px-2 bg-ink-50 border border-ink-300/70 text-ink-900"
                style={{ borderRadius: 'var(--radius-xs)' }} value={theme} onChange={e => setTheme(e.target.value)}
                placeholder="例：少年被逐出宗门后觉醒隐藏血脉，踏上复仇与守护之路" />
            </label>
          ) : (
            <label className="text-[12px] text-ink-600 md:col-span-2">批量主题（每行一个，最多 50）
              <textarea className="mt-1 w-full h-28 px-2 py-1 bg-ink-50 border border-ink-300/70 text-ink-900"
                style={{ borderRadius: 'var(--radius-xs)' }} value={batchThemes} onChange={e => setBatchThemes(e.target.value)}
                placeholder={'少年觉醒血脉复仇\n都市程序员获得时间回溯\n末世幸存者重建家园'} />
            </label>
          )}
          <label className="text-[12px] text-ink-600">题材
            <input className="mt-1 w-full h-9 px-2 bg-ink-50 border border-ink-300/70 text-ink-900"
              style={{ borderRadius: 'var(--radius-xs)' }} value={genre} onChange={e => setGenre(e.target.value)} />
          </label>
          <div className="grid grid-cols-2 gap-3">
            <label className="text-[12px] text-ink-600">目标章数
              <input type="number" className="mt-1 w-full h-9 px-2 bg-ink-50 border border-ink-300/70 text-ink-900"
                style={{ borderRadius: 'var(--radius-xs)' }} value={target} onChange={e => setTarget(Number(e.target.value) || 1)} />
            </label>
            <label className="text-[12px] text-ink-600">每章字数
              <input type="number" className="mt-1 w-full h-9 px-2 bg-ink-50 border border-ink-300/70 text-ink-900"
                style={{ borderRadius: 'var(--radius-xs)' }} value={words} onChange={e => setWords(Number(e.target.value) || 2500)} />
            </label>
          </div>
        </div>
        <div className="mt-3">
          <button className="btn-primary" disabled={busy} onClick={tab === 'single' ? createSingle : createBatch}>
            {busy ? '提交中…' : (tab === 'single' ? '创建' : '批量创建并自动生成')}
          </button>
        </div>
      </div>

      {loading ? <div className="text-sm text-ink-500">加载中…</div> : items.length === 0 ? (
        <div className="text-sm text-ink-500 py-10 text-center">还没有创作任务，点击上方创建。</div>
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

// ============================ 工作台 ============================
const TABS = [
  ['concept', '立意'], ['bible', '设定圣经'], ['characters', '角色'],
  ['outline', '大纲'], ['chapters', '章节'], ['qa', '质检'],
] as const;

function NovelStudio({ jobId }: { jobId: string }) {
  const [job, setJob] = useState<any>(null);
  const [chapters, setChapters] = useState<any[]>([]);
  const [payload, setPayload] = useState<any>(null);
  const [tab, setTab] = useState<typeof TABS[number][0]>('chapters');
  const [msg, setMsg] = useState('');
  const [err, setErr] = useState('');
  const [busy, setBusy] = useState(false);
  // editors
  const [bibleText, setBibleText] = useState('');
  const [charText, setCharText] = useState('');
  const [outlineText, setOutlineText] = useState('');
  // chapter
  const [idx, setIdx] = useState<number | null>(null);
  const [content, setContent] = useState('');
  const [version, setVersion] = useState<number | null>(null);
  const [chapterQa, setChapterQa] = useState<any>(null);

  const loadJob = useCallback(async () => {
    try {
      const [j, c] = await Promise.all([api.novelGet(jobId), api.novelChapters(jobId)]);
      setJob(j);
      setChapters(c.items || []);
    } catch (e) { setErr(errMsg(e)); }
  }, [jobId]);

  const loadPayload = useCallback(async () => {
    try {
      const p = await api.novelPayload(jobId);
      setPayload(p);
      setBibleText(p.bible ? JSON.stringify(p.bible, null, 2) : '');
      setCharText(p.characters ? JSON.stringify(p.characters, null, 2) : '');
      setOutlineText(p.outline?.chapters ? JSON.stringify(p.outline.chapters, null, 2) : '');
    } catch (e) { setErr(errMsg(e)); }
  }, [jobId]);

  useEffect(() => { loadJob(); loadPayload(); const id = setInterval(loadJob, 5000); return () => clearInterval(id); }, [loadJob, loadPayload]);

  const loadChapter = useCallback(async (i: number) => {
    try {
      const d = await api.novelChapter(jobId, i);
      setContent(d.content || ''); setVersion(d.version); setChapterQa(d.qa);
    } catch (e) { setErr(errMsg(e)); }
  }, [jobId]);

  useEffect(() => { if (idx != null) loadChapter(idx); }, [idx, loadChapter]);

  const act = async (stage: string, body?: Record<string, any>) => {
    setBusy(true); setErr(''); setMsg('');
    try { const r = await api.novelStage(jobId, stage, body); setMsg(`${stage} 已入队（${r.queued}）`); setTimeout(loadJob, 800); }
    catch (e) { setErr(errMsg(e)); } finally { setBusy(false); }
  };

  const runAll = async () => {
    setBusy(true); setErr(''); setMsg('');
    try { await api.novelRunAll(jobId); setMsg('一键成书已入队（将自动完成全流程）'); }
    catch (e) { setErr(errMsg(e)); } finally { setBusy(false); }
  };

  const toAudio = async () => {
    setBusy(true); setErr(''); setMsg('');
    try { const r = await api.novelToAudiobook(jobId, false); setMsg(`已转有声书项目 ${r.project_id}（${r.status}）`); }
    catch (e) { setErr(errMsg(e)); } finally { setBusy(false); }
  };

  const saveText = async (kind: 'bible' | 'characters' | 'outline') => {
    setErr(''); setMsg('');
    try {
      if (kind === 'bible') await api.novelPatchBible(jobId, JSON.parse(bibleText || '{}'));
      else if (kind === 'characters') await api.novelPatchCharacters(jobId, JSON.parse(charText || '[]'));
      else await api.novelPatchOutline(jobId, JSON.parse(outlineText || '[]'));
      setMsg('已保存'); await loadPayload();
    } catch (e) { setErr('保存失败（JSON 格式错误？）：' + errMsg(e)); }
  };

  const saveChapter = async () => {
    if (idx == null) return;
    setErr(''); setMsg('');
    try {
      const r = await api.novelPatchChapter(jobId, idx, content, version ?? undefined);
      setVersion(r.version); setMsg(`已保存为 v${r.version}`); await loadJob();
    } catch (e) { setErr(errMsg(e)); }
  };

  const del = async () => {
    if (!confirm('确认删除该创作任务及全部数据？')) return;
    try { await api.novelDelete(jobId); goto('#/novel'); } catch (e) { setErr(errMsg(e)); }
  };

  if (!job) return <div className="text-sm text-ink-500">加载中… {err}</div>;

  const progress = job.progress || {};
  return (
    <div>
      <div className="flex items-start justify-between mb-3 gap-3">
        <div className="min-w-0">
          <a href="#/novel" className="text-[12px] text-ink-500">← 返回列表</a>
          <h1 className="text-xl font-semibold text-white mt-1 truncate">{job.title || '(未命名)'}</h1>
          <div className="mt-1 flex items-center gap-2 text-[12px] text-ink-500 flex-wrap">
            <Badge text={job.stage} /><Badge text={job.status} tone={statusTone(job.status)} />
            <span>成本 ¥{job.cost_cny ?? 0} / 预算 ¥{job.budget_cny ?? 0}</span>
            {typeof progress.percent === 'number' && <span>进度 {progress.percent}%（{progress.chapter_done ?? 0}/{progress.chapter_total ?? '?'}）</span>}
            {job.project_id && <span>有声书项目 {String(job.project_id).slice(0, 8)}…</span>}
          </div>
        </div>
        <div className="flex items-center gap-2 flex-wrap justify-end">
          {(['md','txt','epub','docx'] as const).map(fmt => (
            <button key={fmt} className="btn-secondary"
              onClick={() => downloadAuthed(`/api/novel/jobs/${jobId}/export?format=${fmt}`, `book.${fmt}`).catch(e => setErr(errMsg(e)))}>{fmt}</button>
          ))}
          <button className="btn-secondary" onClick={() => downloadAuthed(`/api/novel/jobs/${jobId}/publish-package`, 'publish_package.zip').catch(e => setErr(errMsg(e)))}>上架包</button>
          <button className="btn-secondary" disabled={busy} onClick={runAll}>一键成书</button>
          <button className="btn-primary" disabled={busy} onClick={toAudio}>转有声书</button>
        </div>
      </div>

      {err && <div className="mb-2 text-[12px]" style={{ color: 'rgb(var(--status-error-fg))' }}>{err}</div>}
      {msg && <div className="mb-2 text-[12px]" style={{ color: 'rgb(var(--status-success-fg))' }}>{msg}</div>}

      <div className="flex flex-wrap gap-2 mb-3">
        {([['concept', '①立意'], ['bible', '②圣经'], ['characters', '③角色'], ['outline', '④大纲'], ['freeze', '⑤冻结章纲']] as const).map(([s, l]) => (
          <button key={s} className="btn-secondary" disabled={busy} onClick={() => act(s)}>{l}</button>
        ))}
        <button className="btn-secondary" disabled={busy} onClick={() => act('write')}>写全部</button>
        <button className="btn-secondary" disabled={busy} onClick={() => act('qa')}>全部质检</button>
        <button className="btn-secondary" disabled={busy} onClick={() => act('finalize')}>定稿</button>
        <button className="btn-secondary" disabled={busy} onClick={() => api.novelPause(jobId).then(loadJob)}>暂停</button>
        <button className="btn-secondary" disabled={busy} onClick={() => api.novelResume(jobId).then(loadJob)}>恢复</button>
        <button className="btn-secondary" disabled={busy} onClick={() => api.novelCancel(jobId).then(loadJob)}>取消</button>
        <button className="btn-secondary" style={{ color: 'rgb(var(--status-error-fg))' }} onClick={del}>删除</button>
        <button className="btn-secondary" onClick={loadPayload}>刷新数据</button>
      </div>

      <div className="flex gap-2 mb-3 border-b border-ink-300/70">
        {TABS.map(([k, label]) => (
          <button key={k} onClick={() => setTab(k)}
            className={`px-3 h-9 text-[13px] ${tab === k ? 'text-white border-b-2' : 'text-ink-500'}`}
            style={tab === k ? { borderColor: 'rgb(var(--brand-500))' } : undefined}>{label}</button>
        ))}
      </div>

      {tab === 'concept' && (
        <Section>
          {payload?.concept ? (
            <div className="text-[13px] text-ink-700 space-y-2">
              <div><b className="text-white">书名：</b>{payload.concept.title}</div>
              <div><b className="text-white">一句话：</b>{payload.concept.premise}</div>
              <div><b className="text-white">题材/受众：</b>{payload.concept.genre} / {payload.concept.audience}</div>
              <div><b className="text-white">卖点：</b>{(payload.concept.selling_points || []).join('、')}</div>
            </div>
          ) : <Empty text="尚未生成立意。点击上方「①立意」。" />}
        </Section>
      )}

      {tab === 'bible' && (
        <Section>
          <Editor value={bibleText} onChange={setBibleText} onSave={() => saveText('bible')} hint="设定圣经 JSON（world/power_system/timeline/factions/glossary）" />
        </Section>
      )}
      {tab === 'characters' && (
        <Section>
          <Editor value={charText} onChange={setCharText} onSave={() => saveText('characters')} hint="角色数组 JSON（name/role/personality/goal/arc/knowledge_boundary…）" />
        </Section>
      )}
      {tab === 'outline' && (
        <Section>
          <Editor value={outlineText} onChange={setOutlineText} onSave={() => saveText('outline')} hint="章纲数组 JSON（idx/title/goal/conflict/key_events/hooks/word_target）" />
        </Section>
      )}

      {tab === 'chapters' && (
        <div className="grid grid-cols-1 lg:grid-cols-[260px_1fr] gap-4">
          <Section className="!p-2 max-h-[600px] overflow-y-auto">
            <div className="text-[12px] text-ink-500 px-1 py-1">章节（{chapters.length}）</div>
            {chapters.length === 0 && <div className="text-[12px] text-ink-500 px-1 py-2">尚无章节，先「写全部」或「一键成书」。</div>}
            {chapters.map((c) => (
              <button key={c.chapter_idx} onClick={() => setIdx(c.chapter_idx)}
                className={`w-full text-left px-2 py-1.5 text-[12px] flex items-center justify-between ${idx === c.chapter_idx ? 'bg-brand-600 text-white' : 'text-ink-700 hover:bg-ink-200'}`}
                style={{ borderRadius: 'var(--radius-xs)' }}>
                <span className="truncate">第{c.chapter_idx}章 {c.title || ''}</span>
                <span className="tabular-nums text-[11px] opacity-80">{c.word_count}字 {c.status !== 'final' ? `·${c.status}` : ''}</span>
              </button>
            ))}
          </Section>
          <Section>
            {idx == null ? <Empty text="选择左侧章节查看/编辑。" /> : (
              <>
                <div className="flex items-center justify-between mb-2">
                  <div className="text-[13px] text-white">第{idx}章 {version != null && <span className="text-ink-500">v{version}</span>}</div>
                  <div className="flex gap-2">
                    <button className="btn-secondary" disabled={busy} onClick={() => act('write', { chapter_idx: idx })}>重生成</button>
                    <button className="btn-secondary" disabled={busy} onClick={() => act('qa', { chapter_idx: idx })}>质检本章</button>
                    <button className="btn-primary" onClick={saveChapter}>保存修订</button>
                  </div>
                </div>
                <textarea className="w-full h-[420px] px-2 py-2 bg-ink-50 border border-ink-300/70 text-ink-900 text-[13px] leading-relaxed"
                  style={{ borderRadius: 'var(--radius-xs)', fontFamily: 'inherit' }} value={content} onChange={e => setContent(e.target.value)} />
              </>
            )}
          </Section>
        </div>
      )}

      {tab === 'qa' && (
        <Section>
          {chapterQa ? (
            <div className="text-[13px] text-ink-700">
              <div className="mb-2">判定：<Badge text={chapterQa.verdict} tone={statusTone(chapterQa.verdict)} /> 综合分：{chapterQa.scores?.overall ?? '-'}</div>
              <div className="grid grid-cols-2 md:grid-cols-4 gap-2 mb-3">
                {Object.entries(chapterQa.scores || {}).map(([k, v]) => (
                  <div key={k} className="p-2 border border-ink-300/60" style={{ borderRadius: 'var(--radius-xs)' }}>
                    <div className="text-[11px] text-ink-500">{k}</div><div className="text-white tabular-nums">{String(v)}</div>
                  </div>
                ))}
              </div>
              {(chapterQa.issues || []).length > 0 && (
                <ul className="list-disc pl-5 space-y-1">
                  {chapterQa.issues.map((it: any, i: number) => (
                    <li key={i}>[{it.severity}] {it.dimension}: {it.suggestion || it.evidence}</li>
                  ))}
                </ul>
              )}
            </div>
          ) : <Empty text={idx == null ? '先在「章节」里选一章，或点「质检本章」。' : '本章暂无质检结果。'} />}
        </Section>
      )}
    </div>
  );
}

function Section({ children, className }: { children: React.ReactNode; className?: string }) {
  return <div className={`border border-ink-300/70 p-3 ${className || ''}`} style={{ borderRadius: 'var(--radius-md)', background: 'rgb(var(--ink-100))' }}>{children}</div>;
}

function Empty({ text }: { text: string }) {
  return <div className="text-[13px] text-ink-500 py-8 text-center">{text}</div>;
}

function Editor({ value, onChange, onSave, hint }: { value: string; onChange: (v: string) => void; onSave: () => void; hint: string }) {
  return (
    <div>
      <div className="flex items-center justify-between mb-2">
        <div className="text-[12px] text-ink-500">{hint}</div>
        <button className="btn-primary" onClick={onSave}>保存</button>
      </div>
      <textarea className="w-full h-[480px] px-2 py-2 bg-ink-50 border border-ink-300/70 text-ink-900 text-[12px] leading-relaxed"
        style={{ borderRadius: 'var(--radius-xs)', fontFamily: 'monospace' }} value={value} onChange={e => onChange(e.target.value)} />
    </div>
  );
}
