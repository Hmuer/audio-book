'use client';

import { useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import { api } from '@/lib/api';
import { genresForAudience, subsOf, NOVEL_GENRES, type Audience } from '@/lib/novelGenres';

/** 补全后创建模式：预填灵感 payload 已有字段（§5.4.1） */
export type CreateNovelPrefill = {
  audience?: Audience;
  genre?: string;
  subgenre?: string;
  theme?: string;
  notes?: string;
  target_chapters?: number;
  words_per_chapter?: number;
};

/** 补全后创建模式的提交值（与创建小说的请求字段同构） */
export type CreateNovelValues = {
  theme: string;
  notes: string;
  genre: string;
  subgenre: string;
  audience: Audience;
  target_chapters: number;
  words_per_chapter: number;
};

type Props = {
  open: boolean;
  onClose: () => void;
  onCreated: (job: any) => void;
  /** 弹窗标题（默认「新建小说」；补全模式传「补全后创建小说」） */
  dialogTitle?: string;
  /** 主操作文案（默认「创建并进入工作台」） */
  submitLabel?: string;
  /** 预填字段：打开时覆盖表单初值 */
  prefill?: CreateNovelPrefill;
  /**
   * 自定义提交：传入后不再直连 POST /api/novel/jobs，而是把表单值交给这里
   * （灵感「补全后创建」用：带 overrides 调 POST /api/inspirations/{id}/create）。
   * 抛错时错误文案展示在弹窗内。
   */
  customSubmit?: (values: CreateNovelValues) => Promise<void>;
};

export default function CreateNovelDialog({ open, onClose, onCreated, dialogTitle, submitLabel, prefill, customSubmit }: Props) {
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

  const options = (() => {
    const base = genresForAudience(audience);
    // 补全模式：预填题材可能不在当前受众的题材列表里，附加进列表避免选择被静默改写
    if (customSubmit && genre && !base.some(g => g.name === genre)) {
      const hit = NOVEL_GENRES.find(g => g.name === genre);
      if (hit) return [...base, hit];
    }
    return base;
  })();
  const current = options.find(g => g.name === genre) || options[0];
  const subs = subsOf(current?.name || genre);

  useEffect(() => {
    if (!open) return;
    setError('');
    api.novelLimits().then(setLimits).catch(() => {});
    // 预填模式：用灵感 payload 已有字段覆盖表单初值
    if (prefill) {
      const pf = prefill;
      const aud: Audience = pf.audience === 'female' ? 'female' : 'male';
      setAudience(aud);
      const g = NOVEL_GENRES.find(x => x.name === pf.genre);
      if (g) {
        setGenre(g.name);
        setSubgenre(g.subs.includes(String(pf.subgenre)) ? String(pf.subgenre) : g.subs[0]);
      } else {
        const first = genresForAudience(aud)[0];
        setGenre(first.name);
        setSubgenre(first.subs[0]);
      }
      setTheme(String(pf.theme || ''));
      setSuggestion('');
      setNotes(String(pf.notes || ''));
      setTarget(Number(pf.target_chapters) > 0 ? Number(pf.target_chapters) : 20);
      setWords(Number(pf.words_per_chapter) >= 300 ? Number(pf.words_per_chapter) : 2500);
      setRec(null);
      setRound(0);
      setHistory([]);
      setLastInfo(null);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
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
      if (customSubmit) {
        // 补全后创建：同一套表单与校验，提交交给调用方（灵感层 create 接口 + overrides）
        await customSubmit({
          theme, notes, genre: current?.name || genre, subgenre, audience,
          target_chapters: target, words_per_chapter: words,
        });
        onCreated(null);
      } else {
        const job = await api.novelCreate({
          theme, notes, genre: current?.name || genre, subgenre, audience,
          target_chapters: target, words_per_chapter: words,
          mode: 'collab', goal: 'audiobook',
        });
        onCreated(job);
      }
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

  // portal 挂 body：design-language §3.7 硬规则。父级容器的动画 transform 会把
  // position:fixed 的包含块从视口改成本地，弹窗必须挂到 document.body 才能全屏居中。
  if (typeof document === 'undefined') return null;
  return createPortal(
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
            <h3 className="text-[16px] font-semibold text-white leading-tight">{dialogTitle || '新建小说'}</h3>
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
          </section>

          <section className="rounded-lg px-3.5 py-3" style={{ background: 'rgb(var(--ink-50))', border: '1px solid rgb(var(--ink-300))' }}>
            <div className="flex items-center justify-between gap-2 mb-2">
              <div className="text-[12px] font-medium text-white">补充意见 <span className="text-[10.5px] font-normal text-ink-500">AI 优化会引用，可多轮打磨</span></div>
              <button type="button" className="btn-ghost shrink-0 !py-1 !px-3 text-[11.5px] inline-flex items-center justify-center gap-1.5"
                disabled={aiBusy || busy} onClick={optimizeTheme}>
                {aiBusy ? <><span className="w-3 h-3 border border-brand-400 border-t-transparent rounded-full animate-spin" />优化中…</> : '✨ AI 优化主题'}
              </button>
            </div>
            <textarea className="textarea w-full !min-h-[52px] !h-[52px] text-[12px] leading-5" value={suggestion} maxLength={2000}
              onChange={e => setSuggestion(e.target.value)}
              placeholder="例如：女主不要恋爱脑；前任必须追悔莫及；希望前三章就有末日危机；保留‘囤货’和‘隐居’关键词……" />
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
            <button type="button" className="btn-primary" disabled={busy || aiBusy} onClick={create}>{busy ? '创建中…' : (submitLabel || '创建并进入工作台')}</button>
          </div>
        </div>
      </div>
    </div>,
    document.body
  );
}
