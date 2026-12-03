'use client';

import { useEffect, useState } from 'react';
import { api } from '@/lib/api';
import { genresForAudience, subsOf, type Audience } from '@/lib/novelGenres';

type Props = {
  open: boolean;
  onClose: () => void;
  onCreated: (job: any) => void;
};

export default function CreateNovelDialog({ open, onClose, onCreated }: Props) {
  const initialGenre = genresForAudience('male')[0];
  const [audience, setAudience] = useState<Audience>('male');
  const [genre, setGenre] = useState(initialGenre.name);
  const [subgenre, setSubgenre] = useState(initialGenre.subs[0]);
  const [theme, setTheme] = useState('');
  const [suggestion, setSuggestion] = useState('');
  const [notes, setNotes] = useState('');
  const [target, setTarget] = useState(20);
  const [words, setWords] = useState(2500);
  const [limits, setLimits] = useState<any>({ max_chapters: 10000, max_words_per_chapter: 100000, min_words_per_chapter: 300, segment_words: 3500 });
  const [busy, setBusy] = useState(false);
  const [aiBusy, setAiBusy] = useState(false);
  const [error, setError] = useState('');
  const [rec, setRec] = useState<any>(null);
  const [round, setRound] = useState(0);
  const [history, setHistory] = useState<string[]>([]);
  const [lastInfo, setLastInfo] = useState<any>(null);

  const options = genresForAudience(audience);
  const current = options.find(g => g.name === genre) || options[0];
  const subs = subsOf(current?.name || genre);

  useEffect(() => {
    if (!open) return;
    setError('');
    api.novelLimits().then(setLimits).catch(() => {});
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape' && !busy && !aiBusy) onClose(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, busy, aiBusy, onClose]);

  const pickAudience = (next: Audience) => {
    setAudience(next);
    const first = genresForAudience(next)[0];
    setGenre(first.name);
    setSubgenre(first.subs[0]);
    setRec(null);
  };

  const pickGenre = (name: string) => {
    const hit = options.find(g => g.name === name);
    if (!hit) return;
    setGenre(hit.name);
    setSubgenre(hit.subs[0]);
    setRec(null);
  };

  const optimizeTheme = async () => {
    if (!theme.trim()) { setError('请先填写主题，AI 需要基于你的原始想法优化。'); return; }
    setAiBusy(true); setError('');
    try {
      const r = await api.novelOptimizeTheme({
        theme, suggestion, notes, genre, subgenre, audience,
        words_per_chapter: words, target_chapters: target,
      });
      setHistory(h => [...h, theme]);
      setTheme(r.optimized_theme || theme);
      setLastInfo(r);
      setRound(n => n + 1);
      setSuggestion('');
    } catch (e: any) {
      setError(String(e?.message || e || 'AI 优化失败，请稍后重试').replace(/^HTTP \d+:\s*/, ''));
    } finally { setAiBusy(false); }
  };

  const undoTheme = () => {
    if (!history.length) return;
    const prev = history[history.length - 1];
    setHistory(h => h.slice(0, -1));
    setTheme(prev);
    setRound(n => Math.max(0, n - 1));
    setLastInfo(null);
  };

  const recommend = async () => {
    if (!theme.trim()) { setError('请先填写主题，再让 AI 推荐章数。'); return; }
    setAiBusy(true); setError('');
    try {
      const r = await api.novelRecommendChapters({
        theme, suggestion, notes, genre, subgenre, audience, words_per_chapter: words,
      });
      setRec(r);
      setTarget(r.recommended_chapters);
    } catch (e: any) {
      setError(String(e?.message || e || 'AI 推荐失败，请稍后重试').replace(/^HTTP \d+:\s*/, ''));
    } finally { setAiBusy(false); }
  };

  const create = async () => {
    if (!theme.trim()) { setError('请填写主题内容。'); return; }
    const maxCh = Number(limits.max_chapters || 10000);
    const maxW = Number(limits.max_words_per_chapter || 100000);
    if (!Number.isFinite(target) || target < 1 || target > maxCh) {
      setError(`目标章数需在 1–${maxCh.toLocaleString()} 之间`); return;
    }
    if (!Number.isFinite(words) || words < 300 || words > maxW) {
      setError(`每章字数需在 300–${maxW.toLocaleString()} 之间`); return;
    }
    setBusy(true); setError('');
    try {
      const job = await api.novelCreate({
        theme, notes, genre, subgenre, audience,
        target_chapters: target, words_per_chapter: words,
        mode: 'collab', goal: 'audiobook',
      });
      onCreated(job);
    } catch (e: any) {
      setError(String(e?.message || e || '创建失败，请稍后重试').replace(/^HTTP \d+:\s*/, ''));
    } finally { setBusy(false); }
  };

  if (!open) return null;

  const chip = (active: boolean) => ({
    borderRadius: 'var(--radius-sm)',
    background: active ? 'rgba(var(--brand-600),0.9)' : 'rgb(var(--ink-200))',
    color: active ? '#fff' : 'rgb(var(--ink-700))',
    border: `1px solid ${active ? 'rgba(var(--brand-400),0.7)' : 'rgb(var(--ink-300))'}`,
  });

  return (
    <div className="fixed inset-0 z-[70] grid place-items-center p-4"
      style={{ background: 'rgba(0,0,0,0.72)' }}
      onMouseDown={() => { if (!busy && !aiBusy) onClose(); }}>
      <div className="bg-ink-100 border border-ink-300 w-full max-w-[980px] max-h-[93vh] overflow-hidden flex flex-col animate-scale-in shadow-[0_30px_80px_-20px_rgba(0,0,0,0.9)]"
        style={{ borderRadius: 'var(--radius-md)' }}
        onMouseDown={e => e.stopPropagation()}
        role="dialog" aria-modal="true" aria-label="新建小说">
        <div className="relative shrink-0 px-6 py-4 flex items-center justify-between"
          style={{ borderBottom: '1px solid rgb(var(--ink-300))', background: 'rgb(var(--ink-50))' }}>
          <div>
            <h3 className="text-[16px] font-semibold text-white leading-tight">新建小说</h3>
            <div className="text-[11px] text-ink-500 mt-0.5">先选受众，再选题材；主题可以多轮和 AI 一起打磨。</div>
          </div>
          <button type="button" onClick={onClose} disabled={busy || aiBusy} aria-label="关闭"
            className="w-7 h-7 grid place-items-center transition-all text-ink-600 hover:text-ink-900 hover:bg-ink-200"
            style={{ borderRadius: 'var(--radius-xs)' }}>
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>
          </button>
        </div>

        <div className="flex-1 min-h-0 overflow-y-auto px-6 py-5 space-y-6">
          <section>
            <div className="flex items-baseline gap-2 mb-2">
              <span className="text-[13px] font-medium text-white">受众</span>
              <span className="text-[11px] text-ink-500">先选受众，下面的题材会自动切换</span>
            </div>
            <div className="grid grid-cols-2 gap-2 max-w-[440px]">
              {([
                { key: 'male' as const, title: '男频', desc: '热血 · 升级 · 争霸 · 悬疑' },
                { key: 'female' as const, title: '女频', desc: '情感 · 成长 · 关系 · 治愈' },
              ]).map(it => {
                const active = audience === it.key;
                return (
                  <button key={it.key} type="button" onClick={() => pickAudience(it.key)} disabled={busy || aiBusy}
                    className="text-left px-3.5 py-2.5 transition-all"
                    style={chip(active)}>
                    <div className="text-[13px] font-semibold">{it.title}</div>
                    <div className={`text-[10.5px] mt-0.5 ${active ? 'text-white/70' : 'text-ink-500'}`}>{it.desc}</div>
                  </button>
                );
              })}
            </div>
          </section>

          <section className="space-y-3">
            <div>
              <div className="text-[13px] font-medium text-white mb-2">题材大类</div>
              <div className="flex flex-wrap gap-2">
                {options.map(g => {
                  const active = current?.name === g.name;
                  return <button key={g.name} type="button" onClick={() => pickGenre(g.name)} disabled={busy || aiBusy}
                    className="px-3 py-1.5 text-[12px] transition-all" style={chip(active)}>{g.name}</button>;
                })}
              </div>
            </div>
            <div>
              <div className="text-[13px] font-medium text-white mb-2">细分题材</div>
              <div className="flex flex-wrap gap-2">
                {subs.map(s => {
                  const active = subgenre === s;
                  return <button key={s} type="button" onClick={() => { setSubgenre(s); setRec(null); }} disabled={busy || aiBusy}
                    className="px-3 py-1.5 text-[12px] transition-all" style={chip(active)}>{s}</button>;
                })}
              </div>
            </div>
          </section>

          <section>
            <div className="flex items-center justify-between gap-2 mb-1.5">
              <div>
                <span className="text-[13px] font-medium text-white">主题</span>
                <span className="text-[11px] text-ink-500 ml-2">这本书的核心，越具体越好</span>
              </div>
              <span className="text-[10.5px] text-ink-500 tabular-nums">{theme.length} / 4000</span>
            </div>
            <textarea className="textarea w-full !min-h-[150px] text-[13px] leading-6" value={theme} maxLength={4000}
              onChange={e => { setTheme(e.target.value); setRec(null); }}
              placeholder="例：少女被公司辞退后，被邻居中的隐世神秘人提醒末日将至，她开始囤货、隐居、保护自己……" />
            <div className="flex items-center justify-between text-[10.5px] text-ink-500 mt-1">
              <span>建议写清：主角是谁、目标、核心冲突、世界背景和想要的风格。</span>
              <span>支持多段落</span>
            </div>
          </section>

          <section>
            <div className="text-[13px] font-medium text-white mb-1.5">补充意见 <span className="text-[11px] font-normal text-ink-500">AI 优化会引用这里的意见，可多轮打磨</span></div>
            <div className="flex flex-col sm:flex-row gap-2">
              <textarea className="textarea flex-1 !min-h-[76px] text-[12.5px] leading-5" value={suggestion} maxLength={2000}
                onChange={e => setSuggestion(e.target.value)}
                placeholder="例如：女主不要恋爱脑；前任必须追悔莫及；希望前三章就有末日危机；保留‘囤货’和‘隐居’关键词……" />
              <button type="button" className="btn-ghost shrink-0 self-stretch sm:self-auto !px-4 text-[12px] inline-flex items-center justify-center gap-1.5"
                disabled={aiBusy || busy} onClick={optimizeTheme}>
                {aiBusy ? <><span className="w-3 h-3 border border-brand-400 border-t-transparent rounded-full animate-spin" />优化中…</> : '✨ AI 优化主题'}
              </button>
            </div>
            {(round > 0 || lastInfo) && (
              <div className="mt-2 rounded-lg px-3 py-2 text-[11px] leading-relaxed flex items-start gap-2"
                style={{ background: 'rgba(var(--brand-600),0.08)', border: '1px solid rgba(var(--brand-400),0.25)', color: 'rgb(var(--ink-600))' }}>
                <span className="shrink-0 text-brand-300">第 {round} 轮</span>
                <span className="flex-1 min-w-0">
                  {lastInfo?.one_line ? <><b className="text-ink-800">{lastInfo.one_line}</b> · </> : null}
                  {lastInfo?.key_elements?.length ? `关键词：${lastInfo.key_elements.join('、')}` : '已按你的补充意见优化，可继续输入下一轮意见。'}
                </span>
                {history.length > 0 && <button type="button" className="text-[11px] underline underline-offset-2 shrink-0" onClick={undoTheme}>撤销本轮</button>}
              </div>
            )}
          </section>

          <section className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <div>
              <div className="flex items-center justify-between gap-2 mb-1.5">
                <span className="text-[13px] font-medium text-white">目标章数</span>
                <button type="button" className="btn-ghost !py-0.5 !px-2 text-[11px]" onClick={recommend} disabled={aiBusy || busy}>✨ AI 推荐</button>
              </div>
              <input type="number" min={1} max={limits.max_chapters} className="input w-full" value={target}
                onChange={e => { setTarget(Number(e.target.value) || 1); setRec(null); }} />
              {rec && <div className="mt-1 text-[10.5px] text-ink-500 leading-snug">AI 建议 {rec.recommended_chapters} 章（{rec.range_min}–{rec.range_max}）· {Number(rec.estimated_total_words || 0).toLocaleString()} 字{rec.reason ? `；${rec.reason}` : ''}</div>}
            </div>
            <div>
              <div className="text-[13px] font-medium text-white mb-1.5">每章字数</div>
              <input type="number" min={300} max={limits.max_words_per_chapter} className="input w-full" value={words}
                onChange={e => { setWords(Number(e.target.value) || 2500); setRec(null); }} />
              <div className="mt-1 text-[10.5px] text-ink-500">预计总字数约 {(Math.max(0, target) * Math.max(0, words)).toLocaleString()} 字</div>
            </div>
          </section>

          <section>
            <div className="text-[13px] font-medium text-white mb-1.5">其他信息 <span className="text-[11px] font-normal text-ink-500">可选</span></div>
            <textarea className="textarea w-full !min-h-[64px] text-[12px]" value={notes} maxLength={2000} onChange={e => setNotes(e.target.value)}
              placeholder="补充禁忌、风格要求、必须保留的设定或角色关系等" />
          </section>

          {error && <div className="rounded-lg px-3 py-2 text-[12px]" style={{ background: 'rgba(var(--status-error-bg),0.1)', border: '1px solid rgba(var(--status-error-bg),0.3)', color: 'rgb(var(--status-error-fg))' }}>{error}</div>}
        </div>

        <div className="shrink-0 px-6 py-3.5 flex items-center justify-between gap-3"
          style={{ borderTop: '1px solid rgb(var(--ink-300))', background: 'rgb(var(--ink-50))' }}>
          <div className="text-[10.5px] text-ink-500">目标章数 1–{Number(limits.max_chapters || 10000).toLocaleString()} · 每章 300–{Number(limits.max_words_per_chapter || 100000).toLocaleString()} 字</div>
          <div className="flex items-center gap-2">
            <button type="button" className="btn-ghost" disabled={busy || aiBusy} onClick={onClose}>取消</button>
            <button type="button" className="btn-primary" disabled={busy || aiBusy} onClick={create}>{busy ? '创建中…' : '创建并进入工作台'}</button>
          </div>
        </div>
      </div>
    </div>
  );
}
