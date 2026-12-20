'use client';

import { useCallback, useEffect, useState } from 'react';
import { api, errToLog, type DramaProject } from '@/lib/api';
import { relativeTime } from '@/lib/time';
import {
  episodeStatusMeta, fmtMoney, parseFrozen, projectProgressPct, projectStatusMeta, toneChipStyle,
} from '@/lib/drama';
import { NOVEL_GENRES } from '@/lib/novelGenres';
import CreateDramaDialog from '@/components/CreateDramaDialog';
import { DramaProjectNameText } from '@/components/DramaNameText';
import { dramaTextHasToken } from '@/lib/dramaNames';
import { normalizeNameSlots } from '@/lib/placeholder';

/* ============================================================
   AI 漫剧 · 作品库（#/drama）
   规范：docs/design-language.md + docs/ai-manga-ps.md §5.1
   列表不设操作列，整行点击进入工作台
   ============================================================ */

function goto(hash: string) {
  if (typeof window !== 'undefined') window.location.hash = hash;
}
function errMsg(e: unknown): string {
  return String((errToLog(e) as any)?.message || e || '未知错误').replace(/^HTTP \d+:\s*/, '');
}

// ---------------- Toast（右下角，与其它页面同款） ----------------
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

function StatusChip({ status }: { status: string }) {
  const meta = projectStatusMeta(status);
  const s = toneChipStyle(meta.tone);
  return (
    <span className="chip" style={{ background: s.background, color: s.color }}>
      <span className="badge-dot" style={{ backgroundColor: s.color }} />
      {meta.label}
    </span>
  );
}

/** 冻结标记：一眼看出哪些项目停了（未冻结时不渲染，不新增噪音） */
function FrozenChip({ project }: { project: Record<string, any> }) {
  const f = parseFrozen(project);
  if (!f.frozen) return null;
  const s = toneChipStyle('bad');
  return (
    <span className="chip" style={{ background: s.background, color: s.color }}
      title={f.reason ? `已冻结：${f.reason}` : '项目已冻结'}>
      <span className="badge-dot" style={{ backgroundColor: s.color }} />
      已冻结
    </span>
  );
}

function Bar({ percent }: { percent: number }) {
  return (
    <div className="progress-track">
      <div className="progress-fill" style={{ width: `${Math.max(0, Math.min(100, percent))}%` }} />
    </div>
  );
}

/** 无封面字段：用首字色块占位，避免空白列表 */
function CoverTile({ title }: { title: string }) {
  // W405：旧数据标题里若残留 {{...}} 占位符，首字不能显示成花括号
  const plain = String(title || '').replace(/\{\{[^{}]*\}\}/g, '').replace(/\{\{|\}\}/g, '').trim();
  const ch = (plain || '漫').slice(0, 1);
  return (
    <span className="shrink-0 grid place-items-center w-8 h-10 text-[13px] font-semibold text-white"
      style={{
        borderRadius: 'var(--radius-xs)',
        background: 'linear-gradient(135deg, rgb(var(--brand-600)) 0%, rgb(var(--brand-800)) 100%)',
      }} aria-hidden>{ch}</span>
  );
}

/* ============================ 列表页 ============================ */
export default function DramaPage() {
  const { push, view } = useToasts();
  const [items, setItems] = useState<DramaProject[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [createOpen, setCreateOpen] = useState(false);
  // 筛选：状态 / 题材大类 / 关键词
  const [status, setStatus] = useState('');
  const [genre, setGenre] = useState('');
  const [qInput, setQInput] = useState('');
  const [q, setQ] = useState('');

  const load = useCallback(async () => {
    setLoading(true); setError('');
    try {
      const d = await api.dramaList({
        page, page_size: 20,
        status: status || undefined,
        genre_major: genre || undefined,
        q: q || undefined,
      });
      setItems(d.items || []);
      setTotal(Number(d.total ?? 0));
      window.dispatchEvent(new CustomEvent('app:drama-refreshed'));
    } catch (e) {
      setError(errMsg(e));
    } finally { setLoading(false); }
  }, [page, status, genre, q]);

  useEffect(() => { load(); }, [load]);

  const totalPages = Math.max(1, Math.ceil(total / 20));
  const hasFilter = !!(status || genre || q);
  const selCls = 'input !py-1.5 !px-2.5 text-[12px] w-auto';

  return (
    <div className="space-y-5">
      {view}

      {/* 标题区：唯一主操作 ＋新建漫剧，最右 */}
      <div className="flex items-end justify-between gap-4 flex-wrap animate-fade-in">
        <div className="min-w-0">
          <h1 className="headline-lg text-[22px] sm:text-[24px]">AI 漫剧</h1>
          <p className="text-sm text-ink-500 mt-1">剧本 → 分镜 → 画面 → 配音 → 成片，单集推进，视频可后补。</p>
        </div>
        <div className="flex items-center gap-2 shrink-0">
          <button className="btn-ghost" onClick={load}>刷新</button>
          <button className="btn-primary" onClick={() => setCreateOpen(true)}>＋ 新建漫剧</button>
        </div>
      </div>

      {/* 筛选 */}
      <div className="glass-panel px-3.5 py-2.5 flex flex-wrap items-center gap-2">
        <select className={selCls} value={status} onChange={e => { setStatus(e.target.value); setPage(1); }} aria-label="状态">
          <option value="">全部状态</option>
          <option value="draft">草稿</option>
          <option value="in_production">制作中</option>
          <option value="ready">已合成</option>
          <option value="exported">已导出</option>
          <option value="blocked">预算熔断</option>
        </select>
        <select className={selCls} value={genre} onChange={e => { setGenre(e.target.value); setPage(1); }} aria-label="题材大类">
          <option value="">全部题材</option>
          {NOVEL_GENRES.map(g => <option key={g.name} value={g.name}>{g.name}</option>)}
        </select>
        <span className="flex-1" />
        <input className="input !py-1.5 text-[12px] w-40 sm:w-52" placeholder="搜索标题 / 卖点"
          value={qInput} onChange={e => setQInput(e.target.value)}
          onKeyDown={e => { if (e.key === 'Enter') { setQ(qInput.trim()); setPage(1); } }} aria-label="关键词" />
        <button className="btn-ghost !py-1 !px-2.5 text-[11.5px]" onClick={() => { setQ(qInput.trim()); setPage(1); }}>搜索</button>
      </div>

      {/* 列表 */}
      <div className="glass-panel !p-0 overflow-hidden">
        {loading && items.length === 0 ? (
          <div className="p-6 space-y-3">{[1, 2, 3, 4, 5].map(i => <div key={i} className="skeleton h-12 w-full" />)}</div>
        ) : error ? (
          <div className="p-8 text-center">
            <div className="text-[13px] text-ink-700">漫剧项目加载失败</div>
            <div className="text-[12px] text-ink-500 mt-1 break-words">{error}</div>
            <button className="btn-ghost mt-3" onClick={load}>重试</button>
          </div>
        ) : items.length === 0 ? (
          hasFilter ? (
            <div className="py-14 text-center">
              <div className="text-[13px] text-ink-500">没有符合条件的漫剧项目</div>
              <button className="btn-ghost mt-3" onClick={() => { setStatus(''); setGenre(''); setQ(''); setQInput(''); setPage(1); }}>清除筛选</button>
            </div>
          ) : (
            <div className="py-16 text-center">
              <div className="text-[15px] text-ink-700 font-medium">还没有漫剧项目</div>
              <div className="text-[12.5px] text-ink-500 mt-1">新建一个，或从「灵感」一键创建漫剧草稿。</div>
              <button className="btn-primary mt-4" onClick={() => setCreateOpen(true)}>＋ 新建漫剧</button>
            </div>
          )
        ) : (
          <>
            <div className="overflow-x-auto">
              <table className="w-full text-[13px]">
                <thead>
                  <tr className="text-left text-ink-500 border-b border-ink-300/70">
                    <th className="px-4 py-2.5 font-medium">标题</th>
                    <th className="px-4 py-2.5 font-medium hidden sm:table-cell">题材</th>
                    <th className="px-4 py-2.5 font-medium w-[110px]">状态</th>
                    <th className="px-4 py-2.5 font-medium w-[130px]">进度</th>
                    <th className="px-4 py-2.5 font-medium w-[96px] hidden md:table-cell">已合成集</th>
                    <th className="px-4 py-2.5 font-medium w-[104px] hidden lg:table-cell">更新时间</th>
                  </tr>
                </thead>
                <tbody>
                  {items.map(p => {
                    const pct = projectProgressPct(p.episodes_done, p.episodes_target);
                    return (
                      <tr key={p.id} tabIndex={0}
                        onClick={() => goto(`#/drama/${p.id}`)}
                        onKeyDown={e => { if (e.key === 'Enter') goto(`#/drama/${p.id}`); }}
                        className="border-b border-ink-300/40 hover:bg-ink-200/40 transition-colors cursor-pointer">
                        <td className="px-4 py-2.5 min-w-0">
                          <div className="flex items-center gap-2.5 min-w-0">
                            <CoverTile title={p.title} />
                            <div className="min-w-0">
                              <div className="text-white truncate max-w-[260px]">
                                {dramaTextHasToken(p.title)
                                  ? <DramaProjectNameText dramaId={p.id} text={p.title || '(未命名)'} fallbackSlots={normalizeNameSlots(p.name_slots)} />
                                  : (p.title || '(未命名)')}
                              </div>
                              <div className="text-[11px] text-ink-500 truncate max-w-[260px]">
                                {p.logline
                                  ? (dramaTextHasToken(p.logline)
                                    ? <DramaProjectNameText dramaId={p.id} text={p.logline} fallbackSlots={normalizeNameSlots(p.name_slots)} />
                                    : p.logline)
                                  : '—'}
                              </div>
                            </div>
                          </div>
                        </td>
                        <td className="px-4 py-3 text-ink-600 whitespace-nowrap hidden sm:table-cell">
                          {p.genre_major || '—'}{p.genre_minor ? ` · ${p.genre_minor}` : ''}
                        </td>
                        <td className="px-4 py-3">
                          <div className="flex items-center gap-1.5 flex-wrap">
                            <StatusChip status={p.status} />
                            <FrozenChip project={p as any} />
                          </div>
                        </td>
                        <td className="px-4 py-3">
                          <div className="flex items-center gap-2">
                            <div className="flex-1"><Bar percent={pct} /></div>
                            <span className="text-[11px] text-ink-500 tabular-nums w-8">{pct}%</span>
                          </div>
                        </td>
                        <td className="px-4 py-3 text-ink-600 tabular-nums hidden md:table-cell">
                          {p.episodes_done ?? 0} / {p.episodes_target ?? 0}
                        </td>
                        <td className="px-4 py-3 text-ink-500 whitespace-nowrap hidden lg:table-cell">{relativeTime(p.updated_at)}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
            <div className="px-4 py-2.5 flex items-center justify-between gap-3 border-t border-ink-300/70">
              <div className="text-[11px] text-ink-500 tabular-nums">
                共 {total.toLocaleString()} 个 · 第 {page} / {totalPages} 页
                <span className="ml-2">累计花费 {fmtMoney(items.reduce((s, x) => s + Number(x.spent_cny || 0), 0))}</span>
              </div>
              <div className="flex items-center gap-2">
                <button className="btn-ghost !py-1 !px-2.5 text-[11.5px]" disabled={page <= 1} onClick={() => setPage(x => Math.max(1, x - 1))}>上一页</button>
                <button className="btn-ghost !py-1 !px-2.5 text-[11.5px]" disabled={page >= totalPages} onClick={() => setPage(x => x + 1)}>下一页</button>
              </div>
            </div>
          </>
        )}
      </div>

      <CreateDramaDialog
        open={createOpen}
        onClose={() => setCreateOpen(false)}
        onCreated={(project, idempotent) => {
          setCreateOpen(false);
          // 画幅/时长以创建响应为准（响应就是落库后的项目），不读灵感推断值
          const real = [project.aspect_ratio ? `画幅 ${project.aspect_ratio}` : '',
            project.duration_target_sec ? `单集 ${project.duration_target_sec} 秒` : '']
            .filter(Boolean).join(' · ');
          if (idempotent) push('info', '该灵感已有漫剧项目', real ? `已直接打开原项目：${real}` : '已直接打开原项目');
          else push('success', '漫剧项目已创建', real || '已进入工作台，可开始生成剧本');
          goto(`#/drama/${project.id}`);
        }}
        push={push}
      />
    </div>
  );
}
