'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { api, ContentApiError } from '@/lib/api';
import { formatDateTime } from '@/lib/time';
import {
  buildContent, buildResolveBody, collapseLabel, conflictBar, contentTypeDef, countChars,
  estimateRows, invalidationPanel, isLongContent, nextInlineState, parseConflict,
  parseInvalidation, parseVersionList, lastAiWriteAt, planSaveRetry, sourceLabelOf, staleBadge,
  toFormValues, toneChipStyle,
  type ContentConflict, type ContentTypeDef, type InvalidationDecision, type InvalidationView,
  type InlineState,
} from '@/lib/drama';
import DramaContentVersionHistory from '@/components/DramaContentVersionHistory';

/* ============================================================
   内容原位块：正文默认就是可编辑 textarea，保存/冲突/失效都在块内完成。
   不使用全屏模态（版本历史是唯一浮层）。
   ============================================================ */

type Push = (kind: 'success' | 'error' | 'info', title: string, detail?: string) => void;

/* ---- 未保存改动登记：切换 Tab / 集前由父组件询问 ---- */
const dirtyRegistry = new Set<string>();
export function registerInlineDirty(key: string, dirty: boolean) {
  if (dirty) dirtyRegistry.add(key); else dirtyRegistry.delete(key);
}
export function hasInlineDirty(): boolean {
  return dirtyRegistry.size > 0;
}

interface Props {
  targetType: string;
  targetId: string | number;
  /** 对象名（块头展示） */
  label: string;
  /** 追加到 PATCH 请求体的字段（如卷纲降级时的 volume_seq） */
  extraPatch?: Record<string, unknown>;
  onSaved?: (resp: any) => void;
  push: Push;
  /** 折叠阈值（行），默认 12 */
  collapseLines?: number;
  /** 外层容器类名（用于贴合所在卡片） */
  className?: string;
}

export default function DramaInlineContent({
  targetType, targetId, label, extraPatch, onSaved, push, collapseLines = 12, className = '',
}: Props) {
  const def: ContentTypeDef | null = useMemo(() => contentTypeDef(targetType), [targetType]);
  const registryKey = `${targetType}:${targetId}`;

  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState('');
  const [state, setState] = useState<InlineState>({ version: null, etag: '', source: '', locked: false, updatedAt: '' });
  const [values, setValues] = useState<Record<string, string>>({});
  const [original, setOriginal] = useState<Record<string, string>>({});
  const [stale, setStale] = useState<boolean | undefined>(undefined);
  const [aiWriteAt, setAiWriteAt] = useState('');
  const [note, setNote] = useState('');
  const [saving, setSaving] = useState(false);
  const [formError, setFormError] = useState('');
  const [lockedHint, setLockedHint] = useState('');
  const [conflict, setConflict] = useState<ContentConflict | null>(null);
  const [invalidation, setInvalidation] = useState<InvalidationView | null>(null);
  const [decision, setDecision] = useState<InvalidationDecision>('keep_all');
  const [selectedEps, setSelectedEps] = useState<string[]>([]);
  const [resolveNote, setResolveNote] = useState('');
  const [resolveBusy, setResolveBusy] = useState(false);
  const [resolveError, setResolveError] = useState('');
  const [showHistory, setShowHistory] = useState(false);
  const [historyKey, setHistoryKey] = useState(0);
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const savingRef = useRef(false);

  const load = useCallback(async () => {
    setLoading(true); setLoadError('');
    try {
      const raw: any = await api.dramaContentGet(targetType, String(targetId));
      if (def) {
        const v = toFormValues(def, raw?.content ?? {});
        setValues(v); setOriginal(v);
      }
      const n = Number(raw?.version);
      setState({
        version: Number.isFinite(n) ? n : null,
        etag: String(raw?.etag || ''),
        source: String(raw?.source || ''),
        locked: !!raw?.locked,
        updatedAt: String(raw?.created_at || raw?.updated_at || ''),
      });
      setStale(typeof raw?.stale === 'boolean' ? raw.stale : undefined);
      setConflict(null); setLockedHint('');
      try {
        const vs = await api.dramaContentVersions(targetType, String(targetId), 1, 20);
        setAiWriteAt(lastAiWriteAt(parseVersionList(vs).items));
      } catch { setAiWriteAt(''); }
    } catch (e: any) {
      setLoadError(String(e?.message || '读取内容失败'));
    } finally {
      setLoading(false);
    }
  }, [targetType, targetId, def]);

  useEffect(() => { void load(); }, [load]);

  const dirtyKeys = useMemo(
    () => (def ? def.fields.filter(f => (values[f.key] ?? '') !== (original[f.key] ?? '')).map(f => f.key) : []),
    [def, values, original],
  );
  const dirty = dirtyKeys.length > 0;

  /* 未保存保护：登记 + beforeunload */
  useEffect(() => { registerInlineDirty(registryKey, dirty); return () => registerInlineDirty(registryKey, false); }, [registryKey, dirty]);
  useEffect(() => {
    if (!dirty) return;
    const h = (e: BeforeUnloadEvent) => { e.preventDefault(); e.returnValue = ''; };
    window.addEventListener('beforeunload', h);
    return () => window.removeEventListener('beforeunload', h);
  }, [dirty]);

  const totalChars = useMemo(
    () => (def ? def.fields.reduce((n, f) => n + countChars(values[f.key] ?? ''), 0) : 0),
    [def, values],
  );

  const save = async (forcedVersion?: number, retried = false) => {
    if (!def || savingRef.current) return;
    const built = buildContent(def, values);
    if (!built.ok) { setFormError(built.error); return; }
    setFormError(''); setLockedHint(''); setSaving(true); savingRef.current = true;
    try {
      const resp: any = await api.dramaContentPatch(targetType, String(targetId), {
        expected_version: forcedVersion ?? state.version ?? 0,
        content: built.content,
        edit_note: note.trim() || undefined,
        lock: true,
        ...(extraPatch || {}),
      });
      setState(prev => nextInlineState(prev, resp));
      setOriginal({ ...values });
      setNote('');
      setConflict(null);
      setHistoryKey(k => k + 1);
      push('success', '已保存', `v${resp?.version ?? '?'}`);
      const inv = parseInvalidation(resp?.invalidation);
      if (inv && inv.pending) {
        setInvalidation(inv); setDecision('keep_all'); setSelectedEps([]); setResolveNote(''); setResolveError('');
      }
      onSaved?.(resp);
    } catch (e: any) {
      if (e instanceof ContentApiError) {
        const plan = planSaveRetry(e.body);
        if (plan.action === 'locked') { setLockedHint('AI 已锁定该内容，需人工解锁后才能保存'); return; }
        if (plan.action === 'conflict') {
          const c = parseConflict(e.body);
          if (c) { setConflict(c); return; }
        }
        if (plan.action === 'need_version' && !retried) {
          try {
            const cur: any = await api.dramaContentGet(targetType, String(targetId));
            const curV = Number(cur?.version);
            if (Number.isFinite(curV)) { setState(s => ({ ...s, version: curV })); await save(curV, true); return; }
          } catch { /* 落到统一提示 */ }
          setFormError('缺少版本号，且无法读取当前版本；请稍后重试');
          return;
        }
        setFormError(plan.action === 'none' ? plan.message : String(e?.message || '保存失败'));
        return;
      }
      setFormError(String(e?.message || '保存失败'));
    } finally {
      setSaving(false); savingRef.current = false;
    }
  };

  const revert = () => { setValues({ ...original }); setConflict(null); setFormError(''); };

  const resolve = async () => {
    if (!invalidation) return;
    const built = buildResolveBody(decision, selectedEps, resolveNote);
    if (!built.ok) { setResolveError(built.error); return; }
    setResolveError(''); setResolveBusy(true);
    try {
      const resp: any = await api.dramaResolveInvalidation(invalidation.id, built.body);
      const dropped = Array.isArray(resp?.discarded_episode_ids) ? resp.discarded_episode_ids.length : 0;
      push('success', '已处理失效', decision === 'keep_all' ? '下游产物全部保留' : `已作废 ${dropped} 集`);
      setInvalidation(null);
      onSaved?.(resp);
    } catch (e: any) {
      setResolveError(String(e?.message || '提交失败'));
    } finally {
      setResolveBusy(false);
    }
  };

  if (!def) {
    return <div className="text-[11px] text-ink-500">未知的内容类型：{targetType}</div>;
  }

  const src = state.source ? sourceLabelOf(state.source) : null;
  const srcStyle = src ? toneChipStyle(src.tone) : null;
  const badge = staleBadge(stale);
  const badgeTone = !badge.determinate ? 'muted' : (stale ? 'warn' : 'ok');
  const badgeStyle = toneChipStyle(badgeTone as any);
  const bar = conflictBar(conflict);
  const panel = invalidationPanel(invalidation);

  return (
    <div className={`space-y-2 ${className}`}>
      {/* 块头细条 */}
      <div className="flex items-center gap-2 flex-wrap text-[11px] text-ink-500">
        <span className="text-[12px] text-white">{label}</span>
        {state.version != null && <span className="tabular-nums">v{state.version}</span>}
        {src && srcStyle && (
          <span className="chip !py-0 !px-1.5 text-[10.5px] !h-[18px] !leading-[18px] align-middle"
            style={{ background: srcStyle.background, color: srcStyle.color }}>
            <span className="badge-dot" style={{ backgroundColor: srcStyle.color }} />
            {src.label}
          </span>
        )}
        <span className="tabular-nums">{totalChars} 字</span>
        <span className="chip !py-0 !px-1.5 text-[10.5px] !h-[18px] !leading-[18px] align-middle"
          style={{ background: badgeStyle.background, color: badgeStyle.color }}
          title={badge.determinate ? undefined : '后端未返回 stale 字段'}>
          <span className="badge-dot" style={{ backgroundColor: badgeStyle.color }} />
          {badge.determinate ? badge.label : `待重生成：${badge.label}`}
        </span>
        {aiWriteAt && <span>AI 最后写入 {formatDateTime(aiWriteAt)}</span>}
        <span className="flex-1" />
        <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]"
          onClick={() => setShowHistory(true)}>版本历史</button>
      </div>

      {loading && <div className="skeleton h-20 w-full" />}
      {!loading && loadError && (
        <div className="text-[11.5px] py-2" style={{ color: 'rgb(var(--status-error-fg))' }}>
          {loadError}
          <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px] ml-2" onClick={() => void load()}>重试</button>
        </div>
      )}

      {/* 字段：正文默认就是 textarea */}
      {!loading && !loadError && def.fields.map(f => {
        const val = values[f.key] ?? '';
        const long = isLongContent(val, collapseLines);
        const isExpanded = !!expanded[f.key];
        const rows = estimateRows(val, f.kind === 'longtext' ? 4 : 3, f.kind === 'longtext' ? 24 : 12);
        const collapsed = long && !isExpanded;
        return (
          <div key={f.key} className="space-y-1">
            <div className="flex items-center gap-1.5 text-[11px] text-ink-500">
              <span>{f.label}</span>
              {f.required && <span style={{ color: 'rgb(var(--status-error-fg))' }}>*</span>}
              {f.hint && <span className="text-[10.5px]">{f.hint}</span>}
              <span className="flex-1" />
              {dirtyKeys.includes(f.key) && (
                <span className="text-[10.5px]" style={{ color: 'rgb(var(--status-warn-fg))' }}>已改动</span>
              )}
            </div>
            {collapsed ? (
              <div className="space-y-1">
                <div className="input text-[12.5px] w-full whitespace-pre-wrap text-ink-600"
                  style={{ maxHeight: `${collapseLines * 18}px`, overflow: 'hidden' }}>
                  {val}
                </div>
                <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]"
                  onClick={() => setExpanded(e => ({ ...e, [f.key]: true }))}>
                  {collapseLabel(val)}
                </button>
              </div>
            ) : (
              <textarea
                className="input text-[12.5px] w-full"
                style={{
                  minHeight: rows * 18,
                  fontFamily: f.kind === 'json' ? 'var(--font-mono, monospace)' : undefined,
                }}
                rows={rows}
                value={val}
                onChange={e => setValues(v => ({ ...v, [f.key]: e.target.value }))}
                onKeyDown={e => {
                  if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') { e.preventDefault(); void save(); }
                }}
              />
            )}
            {long && isExpanded && (
              <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]"
                onClick={() => setExpanded(e => ({ ...e, [f.key]: false }))}>收起</button>
            )}
          </div>
        );
      })}

      {formError && (
        <div className="text-[11px]" style={{ color: 'rgb(var(--status-error-fg))' }}>{formError}</div>
      )}
      {lockedHint && (
        <div className="text-[11px]" style={{ color: 'rgb(var(--status-error-fg))' }}>{lockedHint}</div>
      )}

      {/* 409 冲突条（块内） */}
      {conflict && (
        <div className="surface !p-2.5 flex items-center gap-2 flex-wrap"
          style={{ borderRadius: 'var(--radius-sm)', background: 'rgba(var(--status-error-bg),0.10)', borderColor: 'rgba(var(--status-error-bg),0.35)' }}>
          <span className="text-[11.5px]" style={{ color: 'rgb(var(--status-error-fg))' }}>{bar.text}</span>
          <span className="flex-1" />
          <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]"
            onClick={() => { setConflict(null); void load(); }}>
            丢弃我的修改并重新加载
          </button>
          <button type="button" className="btn-primary !py-1 !px-2.5 text-[11px]"
            disabled={!bar.canOverwrite || saving}
            onClick={() => void save(conflict.currentVersion ?? undefined, true)}>
            用我的覆盖{conflict.currentVersion != null ? `（基于 v${conflict.currentVersion} 重试）` : ''}
          </button>
        </div>
      )}

      {/* 失效三选一（块下方就地展开） */}
      {panel.visible && (
        <div className="surface !p-3 space-y-2" style={{ borderRadius: 'var(--radius-sm)' }}>
          <div className="text-[12px] text-white">{panel.title}</div>
          <div className="space-y-1.5">
            {panel.options.map(o => (
              <label key={o.key} className="flex items-start gap-2 text-[11.5px] text-ink-600 cursor-pointer">
                <input type="radio" name={`inv-${registryKey}`} className="mt-0.5"
                  checked={decision === o.key} onChange={() => setDecision(o.key)} />
                <span>
                  <span className="text-white">{o.label}</span>
                  <span className="block text-[10.5px] text-ink-500">{o.desc}</span>
                </span>
              </label>
            ))}
          </div>
          {decision === 'discard_selected' && (
            <div className="flex flex-wrap gap-2 text-[11px] text-ink-600">
              {panel.episodeIds.map(id => (
                <label key={id} className="flex items-center gap-1">
                  <input type="checkbox" checked={selectedEps.includes(id)}
                    onChange={e => setSelectedEps(prev => e.target.checked ? [...prev, id] : prev.filter(x => x !== id))} />
                  {id}
                </label>
              ))}
            </div>
          )}
          <input className="input text-[11.5px]" placeholder="处理说明（可选）"
            value={resolveNote} maxLength={512} onChange={e => setResolveNote(e.target.value)} />
          {resolveError && (
            <div className="text-[11px]" style={{ color: 'rgb(var(--status-error-fg))' }}>{resolveError}</div>
          )}
          <div className="flex items-center gap-2 justify-end">
            <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]" onClick={() => setInvalidation(null)}>稍后处理</button>
            <button type="button" className="btn-primary !py-1 !px-3 text-[11px]"
              disabled={resolveBusy} onClick={() => void resolve()}>
              {resolveBusy ? '提交中…' : '确定'}
            </button>
          </div>
        </div>
      )}

      {/* 块底状态条 */}
      <div className="flex items-center gap-2 flex-wrap text-[11px]">
        {dirty ? (
          <>
            <input className="input text-[11.5px] flex-1 min-w-[160px]" placeholder="修改说明（可选，显示在版本历史）"
              value={note} maxLength={512} onChange={e => setNote(e.target.value)} />
            <span className="text-ink-500">Ctrl/Cmd+Enter 保存</span>
            <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]" onClick={revert} disabled={saving}>撤销</button>
            <button type="button" className="btn-primary !py-1 !px-3 text-[11px]"
              disabled={saving} onClick={() => void save()}>
              {saving ? '保存中…' : '保存'}
            </button>
          </>
        ) : (
          <span className="text-ink-500">
            已保存{state.updatedAt ? ` · 上次修改 ${formatDateTime(state.updatedAt)}` : ''}
          </span>
        )}
      </div>

      {showHistory && (
        <DramaContentVersionHistory
          key={historyKey}
          targetType={targetType} targetId={String(targetId)} currentVersion={state.version}
          onClose={() => setShowHistory(false)}
          onRolledBack={(resp) => {
            void load();
            setHistoryKey(k => k + 1);
            const inv = parseInvalidation(resp?.invalidation);
            if (inv && inv.pending) {
              setInvalidation(inv); setDecision('keep_all'); setSelectedEps([]); setResolveNote(''); setResolveError('');
            }
            onSaved?.(resp);
          }}
          push={push} />
      )}
    </div>
  );
}
