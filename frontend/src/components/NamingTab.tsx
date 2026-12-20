'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { api, errToLog } from '@/lib/api';
import { toneChipStyle } from '@/lib/inspiration';
import {
  NAMING_COPIED_TEXT,
  NAMING_COUNT_OPTIONS,
  NAMING_FILTER_LABEL,
  NAMING_KIND_LABEL_FALLBACK,
  NAMING_TRIAL_TEXT,
  NAMING_UNREADY_DESC,
  NAMING_UNREADY_TITLE,
  buildNamingGenerateBody,
  copyToClipboard,
  isNamingUnavailable,
  mergeLockedCandidates,
  namingAvailabilityText,
  namingCandidatesOf,
  namingCandidateTags,
  namingFilterKeys,
  namingFilterOptions,
  namingLengthInvalid,
  namingLengthRange,
  namingLengthRuleText,
  namingSourceLine,
  namingTrial,
  sortLockedFirst,
  type NamingCandidate,
  type NamingFilterKey,
  type NamingFilterValues,
  type NamingGenerateResp,
  type NamingKind,
} from '@/lib/naming';

/* ============================================================
   灵感 · 起名（W396）
   后端合同（W393）：GET /api/naming/kinds + POST /api/naming/generate。
   本 tab 只做试玩/挑选（不写库、不付费）；选好的名字可复制带走。
   ============================================================ */

type ToastFn = (t: 'success' | 'error' | 'info', title: string, desc?: string) => void;

type FailureView = { unready: boolean; title: string; desc: string };

type DraftValues = { tone: string; surname: string; length: string };

function errorMessage(e: unknown): string {
  return String((errToLog(e) as any)?.message || e || '未知错误').replace(/^HTTP \d+:\s*/, '');
}

function failureViewOf(e: unknown, title: string): FailureView {
  if (isNamingUnavailable(e)) {
    return { unready: true, title: NAMING_UNREADY_TITLE, desc: NAMING_UNREADY_DESC };
  }
  return { unready: false, title, desc: errorMessage(e) };
}

function draftFromFilters(f: NamingFilterValues): DraftValues {
  return {
    tone: String(f.tone ?? ''),
    surname: String(f.surname ?? ''),
    length: String(f.length ?? ''),
  };
}

export default function NamingTab({ push, reloadSignal = 0 }: { push: ToastFn; reloadSignal?: number }) {
  const [kinds, setKinds] = useState<NamingKind[]>([]);
  const [kindsLoading, setKindsLoading] = useState(true);
  const [kindsError, setKindsError] = useState<FailureView | null>(null);
  const [kind, setKind] = useState('');
  const [genToken, setGenToken] = useState(0);

  const [filters, setFilters] = useState<NamingFilterValues>({});
  const [draft, setDraft] = useState<DraftValues>({ tone: '', surname: '', length: '' });
  const [count, setCount] = useState(NAMING_COUNT_OPTIONS[0]);
  const [candidates, setCandidates] = useState<NamingCandidate[]>([]);
  const [locked, setLocked] = useState<string[]>([]);
  const [genLoading, setGenLoading] = useState(false);
  const [genError, setGenError] = useState<FailureView | null>(null);
  const [replacing, setReplacing] = useState('');
  const [copied, setCopied] = useState('');
  const [batchNote, setBatchNote] = useState('');
  const [meta, setMeta] = useState<{ seed?: number; naming_version?: string; quality_tier?: string }>({});

  const reqSeq = useRef(0);
  const copiedTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => () => {
    if (copiedTimer.current) clearTimeout(copiedTimer.current);
  }, []);

  const loadKinds = useCallback(async () => {
    setKindsLoading(true);
    setKindsError(null);
    try {
      const d = await api.namingKinds();
      const items = Array.isArray(d?.items)
        ? d.items.filter(k => k && typeof k.kind === 'string' && k.kind.trim())
        : [];
      if (!items.length) {
        setKinds([]);
        setKind('');
        setCandidates([]);
        setLocked([]);
        setKindsError({ unready: false, title: '暂无可用的起名类型', desc: '起名服务返回的类型列表为空，请稍后重试。' });
        return;
      }
      setKinds(items);
      // 默认选人名（P）；没有 P 就选第一个。刷新时保留当前类型（如果还在）。
      setKind(prev => (items.some(k => k.kind === prev)
        ? prev
        : (items.find(k => k.kind === 'P')?.kind || items[0].kind)));
      setGenToken(t => t + 1);
    } catch (e) {
      setKinds([]);
      setKind('');
      setCandidates([]);
      setLocked([]);
      setKindsError(failureViewOf(e, '起名服务加载失败'));
    } finally {
      setKindsLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadKinds();
  }, [loadKinds, reloadSignal]);

  const activeKind = useMemo(() => kinds.find(k => k.kind === kind) || null, [kinds, kind]);
  const filterKeys = useMemo(() => namingFilterKeys(activeKind?.valid_filters), [activeKind]);

  const filtersKey = useMemo(
    () => JSON.stringify(Object.keys(filters).sort().map(k => [k, (filters as Record<string, string | undefined>)[k]])),
    [filters],
  );

  /**
   * 生成一批候选。
   * - keepLocked=false：清空锁定与旧候选，整批重生成（切换类型 / 改筛选 / 刷新）。
   * - keepLocked=true：保留已锁定项（置顶、不参与替换），其余槽位重新生成（换一批 / 改数量）。
   */
  async function generateBatch(opts: { keepLocked: boolean; countOverride?: number }) {
    if (!kind) return;
    const targetCount = opts.countOverride ?? count;
    const lockedList = opts.keepLocked ? candidates.filter(c => locked.includes(c.name)) : [];
    const seq = ++reqSeq.current;
    setGenLoading(true);
    setGenError(null);
    setBatchNote('');
    setReplacing('');
    setCopied('');
    setCandidates(lockedList);

    if (opts.keepLocked && lockedList.length >= targetCount) {
      setGenLoading(false);
      setBatchNote(`已锁定 ${lockedList.length} 个，已达到数量 ${targetCount}；解锁或增加数量后可继续换一批。`);
      return;
    }

    const requestCount = Math.max(1, targetCount - (opts.keepLocked ? lockedList.length : 0));
    const exclude = opts.keepLocked ? candidates.map(c => c.name) : [];
    const body = buildNamingGenerateBody({
      kind,
      count: requestCount,
      validFilters: activeKind?.valid_filters,
      filters,
      exclude,
    });

    try {
      const resp = await api.namingGenerate(body);
      if (seq !== reqSeq.current) return;
      const fresh = namingCandidatesOf(resp);
      const merged = opts.keepLocked
        ? mergeLockedCandidates(lockedList, fresh, targetCount)
        : fresh.slice(0, targetCount);
      setCandidates(merged);
      setMeta({
        seed: typeof resp?.seed === 'number' ? resp.seed : undefined,
        naming_version: resp?.naming_version,
        quality_tier: resp?.quality_tier,
      });
      if (merged.length < targetCount) {
        setBatchNote(merged.length === 0
          ? '没有符合条件的候选，试试切换类目、放宽筛选，或点「换一批」。'
          : `只找到 ${merged.length} 个符合条件的候选，可放宽筛选或点「换一批」再试。`);
      }
    } catch (e) {
      if (seq !== reqSeq.current) return;
      setGenError(failureViewOf(e, '起名失败'));
    } finally {
      if (seq === reqSeq.current) setGenLoading(false);
    }
  }

  // 切换类型 / 改筛选 / 点顶栏「刷新」→ 整批重置并重新生成
  useEffect(() => {
    if (!kind || kindsLoading || kindsError) return;
    setLocked([]);
    setCopied('');
    setBatchNote('');
    setDraft(draftFromFilters(filters));
    void generateBatch({ keepLocked: false });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [kind, filtersKey, genToken, kindsLoading, kindsError]);

  const changeKind = (next: string) => {
    if (!next || next === kind) return;
    if (copiedTimer.current) clearTimeout(copiedTimer.current);
    setKind(next);
    setFilters({});
    setDraft({ tone: '', surname: '', length: '' });
    setLocked([]);
    setCandidates([]);
    setGenError(null);
    setBatchNote('');
    setCopied('');
    setReplacing('');
    setMeta({});
  };

  const applyFilter = (key: NamingFilterKey, value: string) => {
    const old = filters[key] ?? '';
    if (old === value) return;
    setFilters(prev => {
      const next: NamingFilterValues = { ...prev };
      if (value) next[key] = value;
      else delete next[key];
      return next;
    });
    // 筛选条件变了就是另一批候选：锁定项不再保证符合新条件，先清空
    setLocked([]);
    setCopied('');
  };

  const commitDraft = (key: 'tone' | 'surname' | 'length') => {
    const raw = String(draft[key] ?? '').trim();
    let value = raw;
    if (key === 'length' && raw) {
      const n = Number(raw);
      const range = namingLengthRange(activeKind);
      if (namingLengthInvalid(raw, range)) {
        push('info', namingLengthRuleText(range), '留空表示不限');
        setDraft(d => ({ ...d, length: String(filters.length ?? '') }));
        return;
      }
      value = String(n);
    }
    if ((filters[key] ?? '') === value) return;
    applyFilter(key, value);
  };

  const changeCount = (next: number) => {
    if (!Number.isFinite(next) || next === count) return;
    if (next < lockedCount) {
      push('info', '数量不能小于已锁定数', `当前已锁定 ${lockedCount} 个，请先解锁或选择更大的数量`);
      return;
    }
    setCount(next);
    // 改数量保留已锁定项，其余重新生成（数量变少时 lockedList 可能已达到 / 超过目标）
    void generateBatch({ keepLocked: true, countOverride: next });
  };

  const handleShuffle = () => {
    if (genLoading || replacing) return;
    void generateBatch({ keepLocked: true });
  };

  const toggleLock = (name: string) => {
    setLocked(prev => (prev.includes(name) ? prev.filter(n => n !== name) : [...prev, name]));
    setCopied('');
  };

  const copyName = async (name: string) => {
    const ok = await copyToClipboard(name);
    if (!ok) {
      push('error', '复制失败', '浏览器未允许访问剪贴板，请手动选中名字复制');
      return;
    }
    setCopied(name);
    if (copiedTimer.current) clearTimeout(copiedTimer.current);
    copiedTimer.current = setTimeout(() => setCopied(''), 1600);
  };

  /** 「换一个」：只换这一张卡；exclude = 当前批所有名字（含锁定项），count=1 */
  const replaceOne = async (c: NamingCandidate) => {
    if (!kind || genLoading || replacing) return;
    if (locked.includes(c.name)) return;
    const seq = ++reqSeq.current;
    setReplacing(c.name);
    setGenError(null);
    setCopied('');
    const body = buildNamingGenerateBody({
      kind,
      count: 1,
      validFilters: activeKind?.valid_filters,
      filters,
      exclude: candidates.map(x => x.name),
    });
    try {
      const resp = await api.namingGenerate(body);
      if (seq !== reqSeq.current) return;
      const fresh = namingCandidatesOf(resp)[0];
      if (!fresh) {
        push('info', '没有更多候选', '可以放宽筛选或点「换一批」');
        return;
      }
      if (candidates.some(x => x.name === fresh.name)) {
        push('info', '没有更多候选', '可以放宽筛选或点「换一批」');
        return;
      }
      setCandidates(prev => {
        const idx = prev.findIndex(x => x.name === c.name);
        if (idx < 0) return prev;
        const next = prev.slice();
        next[idx] = fresh;
        return next;
      });
      setMeta(prev => ({
        seed: typeof resp?.seed === 'number' ? resp.seed : prev.seed,
        naming_version: resp?.naming_version ?? prev.naming_version,
        quality_tier: resp?.quality_tier ?? prev.quality_tier,
      }));
    } catch (e) {
      if (seq !== reqSeq.current) return;
      const info = failureViewOf(e, '换一个失败');
      if (info.unready) setGenError(info);
      else push('error', '换一个失败', info.desc);
    } finally {
      if (seq === reqSeq.current) setReplacing('');
    }
  };

  const ordered = useMemo(() => sortLockedFirst(candidates, locked), [candidates, locked]);
  const lockedCount = useMemo(() => candidates.filter(c => locked.includes(c.name)).length, [candidates, locked]);
  const hasFilters = Object.keys(filters).length > 0;
  const activeLabel = activeKind
    ? String(activeKind.label || NAMING_KIND_LABEL_FALLBACK[activeKind.kind] || activeKind.kind)
    : '';
  const trialNow = namingTrial(activeKind?.quality_tier) || namingTrial(meta.quality_tier);
  const availabilityText = namingAvailabilityText(activeKind?.available_count);
  const lengthRange = namingLengthRange(activeKind);
  const lengthRangeText = lengthRange[0] === lengthRange[1] ? String(lengthRange[0]) : `${lengthRange[0]}–${lengthRange[1]}`;
  const shuffleDisabled = genLoading || !!replacing || !kind || (lockedCount > 0 && lockedCount >= count);

  const clearFiltersAndShuffle = () => {
    if (!hasFilters) {
      if (!shuffleDisabled) void generateBatch({ keepLocked: true });
      return;
    }
    setFilters({});
    setDraft({ tone: '', surname: '', length: '' });
    setLocked([]);
    setGenError(null);
    setBatchNote('');
  };

  return (
    <div className="space-y-3 min-w-0" data-naming-tab>
      {/* 说明：工具定位 */}
      <div className="glass-panel !py-2.5 px-3.5 text-[12px] leading-relaxed text-ink-500" data-naming-intro>
        起名是创作辅助工具：按类型给出候选名，可复制、锁定或单独换一个；不创建项目、不扣创作额度，当前不会自动写入作品。
      </div>

      {kindsLoading ? (
        <>
          <div className="glass-panel px-3.5 py-3 space-y-2.5" aria-busy="true" data-naming-loading>
            <div className="flex flex-wrap gap-1.5">
              {Array.from({ length: 8 }).map((_, i) => <div key={i} className="skeleton h-8 w-16 rounded-md" />)}
            </div>
            <div className="skeleton h-8 w-64" />
          </div>
          <CardSkeleton count={10} />
        </>
      ) : kindsError ? (
        <ErrorPanel view={kindsError} onRetry={() => { void loadKinds(); }} />
      ) : kinds.length === 0 ? (
        <div className="glass-panel p-8 text-center" data-naming-empty>
          <div className="text-[14px] text-ink-700">暂无可用的起名类型</div>
          <button className="btn-ghost mt-3" onClick={() => { void loadKinds(); }}>重试</button>
        </div>
      ) : (
        <>
          {/* 类型 chips + 随 kind 动态变化的筛选 */}
          <div className="glass-panel px-3.5 py-3 space-y-2.5" data-naming-filters-panel>
            <div className="flex flex-wrap items-center gap-1.5" data-naming-kinds>
              {kinds.map(k => {
                const active = k.kind === kind;
                const trial = namingTrial(k.quality_tier);
                const label = String(k.label || NAMING_KIND_LABEL_FALLBACK[k.kind] || k.kind);
                return (
                  <button
                    key={k.kind}
                    type="button"
                    onClick={() => changeKind(k.kind)}
                    aria-pressed={active}
                    data-naming-kind={k.kind}
                    className={`inline-flex items-center gap-1 rounded-md border px-2.5 py-1.5 text-[12px] transition-colors ${active ? 'text-white' : 'text-ink-600 hover:text-ink-900'}`}
                    style={active
                      ? { background: 'rgb(var(--brand-600))', borderColor: 'rgb(var(--brand-700))' }
                      : { background: 'rgb(var(--ink-100))', borderColor: 'rgb(var(--ink-300))' }}
                  >
                    <span>{label}</span>
                    {trial && (
                      <span
                        className="rounded-sm px-1 py-0.5 text-[10px] leading-none"
                        data-naming-trial
                        style={{ background: 'rgba(var(--status-warn-bg),0.18)', color: 'rgb(var(--status-warn-fg))' }}
                      >
                        {NAMING_TRIAL_TEXT}
                      </span>
                    )}
                  </button>
                );
              })}
            </div>

            {filterKeys.length > 0 && (
              <div className="flex flex-wrap items-center gap-2" data-naming-filters>
                {filterKeys.map(key => {
                  const label = NAMING_FILTER_LABEL[key];
                  const options = namingFilterOptions(activeKind, key);
                  if (options) {
                    return (
                      <label key={key} className="inline-flex items-center gap-1.5 text-[11.5px] text-ink-500">
                        <span>{label}</span>
                        <select
                          className="input !py-1.5 !px-2.5 text-[12px] w-auto"
                          value={filters[key] ?? ''}
                          onChange={e => applyFilter(key, e.target.value)}
                          aria-label={`${label}筛选`}
                          data-naming-filter={key}
                        >
                          {options.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
                        </select>
                      </label>
                    );
                  }
                  const dk = key as 'tone' | 'surname' | 'length';
                  const placeholder = key === 'tone' ? '如：清冷' : key === 'surname' ? '如：林' : lengthRangeText;
                  const width = key === 'tone' ? 'w-[110px]' : key === 'surname' ? 'w-[92px]' : 'w-[76px]';
                  return (
                    <label key={key} className="inline-flex items-center gap-1.5 text-[11.5px] text-ink-500">
                      <span>{label}</span>
                      <input
                        type={key === 'length' ? 'number' : 'text'}
                        min={key === 'length' ? lengthRange[0] : undefined}
                        max={key === 'length' ? lengthRange[1] : undefined}
                        inputMode={key === 'length' ? 'numeric' : undefined}
                        className={`input-base !py-1.5 !px-2.5 text-[12px] ${width}`}
                        value={draft[dk]}
                        placeholder={placeholder}
                        onChange={e => setDraft(d => ({ ...d, [dk]: e.target.value }))}
                        onBlur={() => commitDraft(dk)}
                        onKeyDown={e => { if (e.key === 'Enter') { e.preventDefault(); commitDraft(dk); } }}
                        title={key === 'length'
                          ? `留空表示不限；当前类型字数范围 ${lengthRange[0]}–${lengthRange[1]}（按回车或离开输入框生效）`
                          : '输入后按回车或离开输入框生效；留空表示不限'}
                        aria-label={`${label}筛选`}
                        data-naming-filter={key}
                      />
                    </label>
                  );
                })}
              </div>
            )}

            <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[11px] text-ink-500" data-naming-kind-meta>
              <span>{activeLabel}</span>
              {trialNow && <span>· {NAMING_TRIAL_TEXT}</span>}
              {availabilityText && <span className="tabular-nums">· {availabilityText}</span>}
            </div>
          </div>

          {/* 固定操作栏：数量 + 换一批 + 已锁定 N */}
          <div className="glass-panel !py-2.5 px-3.5 flex flex-wrap items-center gap-2" data-naming-actions>
            <div className="flex items-center gap-1.5" role="group" aria-label="候选数量">
              <span className="text-[11px] text-ink-500">数量</span>
              {NAMING_COUNT_OPTIONS.map(n => {
                const active = count === n;
                const tooSmall = n < lockedCount;
                return (
                  <button
                    key={n}
                    type="button"
                    onClick={() => changeCount(n)}
                    aria-pressed={active}
                    disabled={tooSmall}
                    title={tooSmall ? `已锁定 ${lockedCount} 个，请先解锁再减少数量` : undefined}
                    data-naming-count={n}
                    className={`rounded-md border px-2 py-1 text-[11.5px] tabular-nums transition-colors disabled:cursor-not-allowed disabled:opacity-40 ${active ? 'text-white' : 'text-ink-600 hover:text-ink-900'}`}
                    style={active
                      ? { background: 'rgb(var(--brand-600))', borderColor: 'rgb(var(--brand-700))' }
                      : { background: 'rgb(var(--ink-100))', borderColor: 'rgb(var(--ink-300))' }}
                  >
                    {n}
                  </button>
                );
              })}
            </div>
            <span className="flex-1" />
            <button
              type="button"
              className="btn-primary !py-1 !px-3 text-[12px]"
              onClick={handleShuffle}
              disabled={shuffleDisabled}
              title={lockedCount > 0 && lockedCount >= count
                ? '全部候选已锁定，请先解锁或增加数量'
                : lockedCount > 0
                  ? `保留已锁定的 ${lockedCount} 个，其余重新生成`
                  : '重新生成整批候选'}
              data-naming-shuffle
            >
              {genLoading ? '生成中…' : '换一批'}
            </button>
            <span
              className="chip"
              data-naming-locked
              style={lockedCount > 0
                ? { background: 'rgba(var(--brand-500),0.16)', color: 'rgb(var(--brand-300))' }
                : { background: 'rgba(var(--status-muted-bg),0.12)', color: 'rgb(var(--status-muted-fg))' }}
            >
              已锁定 {lockedCount}
            </span>
          </div>

          {/* 结果区：加载 / 错误 / 空 / 候选网格 */}
          {genLoading && candidates.length === 0 ? (
            <CardSkeleton count={Math.min(count, 10)} />
          ) : genError && candidates.length === 0 ? (
            <ErrorPanel view={genError} onRetry={() => { void generateBatch({ keepLocked: false }); }} />
          ) : (
            <>
              {genError && candidates.length > 0 && (
                <div
                  className="glass-panel !py-2.5 px-3.5 flex flex-wrap items-center gap-2 text-[12.5px]"
                  style={{ background: 'rgba(var(--status-error-bg),0.08)', borderColor: 'rgba(var(--status-error-bg),0.4)' }}
                  data-naming-error
                  data-naming-unready={genError.unready ? 'true' : 'false'}
                >
                  <span className="text-ink-700">{genError.title}：{genError.desc}</span>
                  <button className="btn-ghost !py-1 !px-2 text-[11px]" onClick={() => { void generateBatch({ keepLocked: true }); }}>重试</button>
                </div>
              )}
              {batchNote && (
                <div className="px-1 text-[11.5px] text-ink-500" role="status" data-naming-note>
                  {batchNote}
                </div>
              )}
              {ordered.length === 0 ? (
                <div className="glass-panel p-8 text-center" data-naming-empty>
                  <div className="text-[14px] text-ink-700">没有符合条件的候选</div>
                  <div className="mt-1 text-[12px] text-ink-500">试试切换类型、放宽筛选，或点「换一批」。</div>
                  <button className="btn-ghost mt-3" onClick={clearFiltersAndShuffle} data-naming-empty-action>
                    {hasFilters ? '清空筛选' : '换一批'}
                  </button>
                </div>
              ) : (
                <div
                  className="grid grid-cols-2 gap-2.5 sm:grid-cols-3 lg:grid-cols-4 xl:grid-cols-5"
                  aria-busy={genLoading || undefined}
                  data-naming-grid
                >
                  {ordered.map(c => (
                    <NamingCard
                      key={c.name}
                      c={c}
                      locked={locked.includes(c.name)}
                      copied={copied === c.name}
                      replacing={replacing === c.name}
                      disabled={genLoading}
                      onCopy={() => { void copyName(c.name); }}
                      onReplace={() => { void replaceOne(c); }}
                      onToggleLock={() => toggleLock(c.name)}
                    />
                  ))}
                </div>
              )}
            </>
          )}
        </>
      )}
    </div>
  );
}

/* ============================ 候选卡片 ============================ */
function NamingCard({ c, locked, copied, replacing, disabled, onCopy, onReplace, onToggleLock }: {
  c: NamingCandidate;
  locked: boolean;
  copied: boolean;
  replacing: boolean;
  disabled: boolean;
  onCopy: () => void;
  onReplace: () => void;
  onToggleLock: () => void;
}) {
  const tags = namingCandidateTags(c);
  const sourceLine = namingSourceLine(c);
  const polyphone = !!c.polyphone;
  return (
    <article
      data-naming-card
      data-naming-name={c.name}
      data-locked={locked ? 'true' : 'false'}
      className={`flex min-w-0 flex-col gap-2 rounded-lg border bg-ink-100 p-3 transition-colors ${locked ? 'border-brand-500' : 'border-ink-300'}`}
    >
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
            {/* 名字大号主信息：点击名字 = 复制 */}
            <button
              type="button"
              onClick={onCopy}
              title="点击复制名字"
              data-naming-copy
              className="group inline-flex max-w-full items-baseline gap-1.5 text-left"
            >
              <span className="break-all text-[20px] font-semibold leading-tight tracking-wide text-white">{c.name}</span>
              {copied ? (
                <span className="shrink-0 text-[10.5px]" style={{ color: 'rgb(var(--status-success-fg))' }} data-naming-copied aria-live="polite">
                  {NAMING_COPIED_TEXT}
                </span>
              ) : (
                <span className="shrink-0 text-[10px] text-ink-500 opacity-0 transition-opacity group-hover:opacity-100 group-focus-visible:opacity-100">复制</span>
              )}
            </button>
          </div>
          {(c.pinyin || polyphone) && (
            <div className="mt-0.5 flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-[11px] text-ink-500" data-naming-pinyin>
              {c.pinyin && <span className="break-words">{c.pinyin}</span>}
              {polyphone && (
                <span
                  className="chip !px-1.5 !py-0.5 text-[10px]"
                  data-naming-polyphone
                  style={{ background: 'rgba(var(--status-warn-bg),0.14)', color: 'rgb(var(--status-warn-fg))' }}
                >
                  多音字
                </span>
              )}
            </div>
          )}
        </div>
        {locked && (
          <span
            className="chip shrink-0 !px-1.5 !py-0.5 text-[10px]"
            data-naming-lock-badge
            style={{ background: 'rgba(var(--brand-500),0.16)', color: 'rgb(var(--brand-300))' }}
          >
            已锁定
          </span>
        )}
      </div>

      {tags.length > 0 && (
        <div className="flex flex-wrap gap-1" data-naming-tags>
          {tags.map(t => {
            const st = toneChipStyle('muted');
            return <span key={t} className="chip !px-1.5 !py-0.5 text-[10.5px]" style={st}>{t}</span>;
          })}
        </div>
      )}

      {/* 出处仅诗词类展示；没有就整行不占位 */}
      {sourceLine && (
        <div className="text-[10.5px] leading-snug text-ink-500" data-naming-source>{sourceLine}</div>
      )}

      <div className="mt-auto flex flex-wrap items-center gap-1 border-t border-ink-300/50 pt-2" data-naming-ops>
        <button
          type="button"
          className="btn-ghost !py-1 !px-2 text-[11px]"
          onClick={onReplace}
          disabled={locked || replacing || disabled}
          title={locked ? '已锁定，先解锁再换' : '只换这一个名字'}
          data-naming-replace
        >
          {replacing ? '换一个…' : '换一个'}
        </button>
        <button
          type="button"
          className="btn-ghost !py-1 !px-2 text-[11px]"
          onClick={onToggleLock}
          aria-pressed={locked}
          data-naming-lock
        >
          {locked ? '解锁' : '锁定'}
        </button>
      </div>
    </article>
  );
}

/* ============================ 加载 / 错误态 ============================ */
function CardSkeleton({ count }: { count: number }) {
  return (
    <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-3 lg:grid-cols-4 xl:grid-cols-5" aria-hidden="true">
      {Array.from({ length: Math.max(0, count) }).map((_, i) => (
        <div key={i} className="rounded-lg border border-ink-300 bg-ink-100 p-3 space-y-2">
          <div className="skeleton h-6 w-20" />
          <div className="skeleton h-3 w-24" />
          <div className="skeleton h-4 w-full" />
        </div>
      ))}
    </div>
  );
}

function ErrorPanel({ view, onRetry }: { view: FailureView; onRetry: () => void }) {
  return (
    <div
      className="glass-panel p-8 text-center"
      data-naming-error
      data-naming-unready={view.unready ? 'true' : 'false'}
    >
      <div className="text-[15px] font-medium text-ink-800">{view.title}</div>
      <div className="mt-1 text-[12.5px] text-ink-500 break-words">{view.desc}</div>
      <button className="btn-ghost mt-4" onClick={onRetry} data-naming-retry>重试</button>
    </div>
  );
}
