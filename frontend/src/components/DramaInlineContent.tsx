'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { api, ContentApiError } from '@/lib/api';
import { formatDateTime } from '@/lib/time';
import {
  assetOptions, assetRefLabel, autoRows, buildResolveBody, collapseLabel, conflictBar, contentTypeDef,
  countChars, estimateRows, invalidationPanel, isLongContent, lastAiWriteAt, listRows, mergeContent,
  nextInlineState, normalizeLines, parseConflict, parseInvalidation, parseVersionList, planSaveRetry,
  sourceLabelOf, staleBadge, toFormValues, toneChipStyle, uncoveredEntries,
  type ContentConflict, type ContentTypeDef, type ContentFieldDef, type InvalidationDecision,
  type InvalidationView, type InlineState,
} from '@/lib/drama';
import DramaContentVersionHistory from '@/components/DramaContentVersionHistory';
import DramaNameText from '@/components/DramaNameText';
import { useDramaNames } from '@/lib/useDramaNames';
import { dramaTextHasToken } from '@/lib/dramaNames';
import type { NameSlotSpec } from '@/lib/placeholder';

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
  /** 已加载的资产（用于场景 / 人物引用下拉与显示名） */
  assets?: Record<string, any>[];
  /** W405：项目起名槽位快照（names 读取失败时回退占位标签用） */
  fallbackNameSlots?: NameSlotSpec[] | null;
}

export default function DramaInlineContent({
  targetType, targetId, label, extraPatch, onSaved, push, collapseLines = 12, className = '', assets,
  fallbackNameSlots,
}: Props) {
  const def: ContentTypeDef | null = useMemo(() => contentTypeDef(targetType), [targetType]);
  const registryKey = `${targetType}:${targetId}`;
  // W405：项目源字段（title/logline/theme/hook/protagonist 等）里的 {{KINDn}} 按已选名渲染；
  // 同一项目只请求一次（useDramaNames 共享缓存），读取失败回退占位标签，不显示原始花括号。
  const namesState = useDramaNames(
    targetType === 'project_outline' ? String(targetId) : null,
    { candidates: 0 },
  );
  const namesSkipped = !!(namesState.data?.skipped || namesState.data?.names_skipped);

  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState('');
  const [state, setState] = useState<InlineState>({ version: null, etag: '', source: '', locked: false, updatedAt: '' });
  const [values, setValues] = useState<Record<string, string>>({});
  const [original, setOriginal] = useState<Record<string, string>>({});
  // 原始 content（合并保存的基线，未覆盖的键靠它保留）
  const [baseContent, setBaseContent] = useState<Record<string, any>>({});
  const [lists, setLists] = useState<Record<string, Record<string, any>[]>>({});
  const [originalLists, setOriginalLists] = useState<Record<string, Record<string, any>[]>>({});
  const [showAdvanced, setShowAdvanced] = useState(false);
  // lines 字段的行列表（可增删单条）
  const [lineRows, setLineRows] = useState<Record<string, string[]>>({});
  const [originalLineRows, setOriginalLineRows] = useState<Record<string, string[]>>({});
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
  const [rawEdit, setRawEdit] = useState<Record<string, boolean>>({});
  const savingRef = useRef(false);

  const load = useCallback(async () => {
    setLoading(true); setLoadError('');
    try {
      const raw: any = await api.dramaContentGet(targetType, String(targetId));
      const content = raw?.content ?? {};
      setBaseContent(content);
      if (def) {
        const v = toFormValues(def, content);
        setValues(v); setOriginal(v);
        const l = listRows(def, content);
        setLists(l); setOriginalLists(l);
        const rows: Record<string, string[]> = {};
        for (const f of def.fields) {
          if (f.kind !== 'lines') continue;
          const raw = v[f.key] ?? '';
          rows[f.key] = raw ? raw.split('\n') : [];
        }
        setLineRows(rows); setOriginalLineRows(JSON.parse(JSON.stringify(rows)));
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
  const dirtyLists = useMemo(
    () => Object.keys(lists).filter(k => JSON.stringify(lists[k]) !== JSON.stringify(originalLists[k] ?? [])),
    [lists, originalLists],
  );
  const dirtyLines = useMemo(
    () => Object.keys(lineRows).filter(k => JSON.stringify(lineRows[k]) !== JSON.stringify(originalLineRows[k] ?? [])),
    [lineRows, originalLineRows],
  );
  const dirty = dirtyKeys.length > 0 || dirtyLists.length > 0 || dirtyLines.length > 0;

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
    const merged: Record<string, any> = { ...values };
    for (const k of Object.keys(lineRows)) merged[k] = lineRows[k];
    const built = mergeContent(def, merged, baseContent, lists);
    if (!built.ok) { setFormError(built.error); return; }
    if (built.notes?.length) setFormError(built.notes.join('；'));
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
      setBaseContent(built.content as Record<string, any>);
      setOriginalLists(JSON.parse(JSON.stringify(lists)));
      setOriginalLineRows(JSON.parse(JSON.stringify(lineRows)));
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

  const revert = () => {
    setValues({ ...original });
    setLists(JSON.parse(JSON.stringify(originalLists)));
    setLineRows(JSON.parse(JSON.stringify(originalLineRows)));
    setConflict(null); setFormError('');
  };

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
  // W405：本块是否有含占位符的项目源字段（有 token 的字段默认按已选名渲染，不直接展示原始 {{...}}）
  const projectNamePreview = targetType === 'project_outline' && !!def && def.fields.some(f =>
    f.kind === 'lines'
      ? (lineRows[f.key] || []).some(r => dramaTextHasToken(r))
      : dramaTextHasToken(values[f.key] ?? ''),
  );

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
        {/* 主操作放块头：长内容时不必滚到底才能保存 */}
        {dirty && (
          <>
            <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]" onClick={revert} disabled={saving}>撤销</button>
            <button type="button" className="btn-primary !py-0.5 !px-2.5 text-[10.5px]" disabled={saving}
              onClick={() => void save()}>{saving ? '保存中…' : '保存'}</button>
          </>
        )}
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

      {!loading && !loadError && projectNamePreview && (
        <div className="flex items-center gap-2 flex-wrap text-[10.5px] text-ink-500" data-name-preview-note>
          <span>
            {namesState.loading && !namesState.data
              ? '正在读取已选名…'
              : namesState.error && !namesState.data
                ? '已选名读取失败，暂按占位标签显示'
                : '含占位符的字段默认按已选名渲染展示；原文保留占位符模板，可点「编辑原文」修改'}
          </span>
          {namesState.error && !namesState.data && (
            <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]"
              onClick={() => { void namesState.refresh(); }}>重试读取已选名</button>
          )}
        </div>
      )}

      {/* 字段：正文默认就是 textarea */}
      {!loading && !loadError && def.fields.filter(f => f.kind !== 'objectList' && f.kind !== 'lines').map(f => {
        const val = values[f.key] ?? '';
        const long = isLongContent(val, collapseLines);
        const isExpanded = !!expanded[f.key];
        // 自适应：按内容行数，min 1–2 行、max 约 10 行，超出滚动
        const rows = autoRows(val, f.kind === 'longtext' ? 2 : 1, 10);
        const hasToken = targetType === 'project_outline' && dramaTextHasToken(val);
        const editingRaw = hasToken && !!rawEdit[f.key];
        const showRendered = hasToken && !editingRaw;
        const collapsed = long && !isExpanded && !editingRaw;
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
            {showRendered ? (
              <div className="space-y-1" data-name-rendered={f.key}>
                <div className="input-base text-[12.5px] w-full whitespace-pre-wrap text-ink-600">
                  <DramaNameText text={val} names={namesState.data} fallbackSlots={fallbackNameSlots} useLedgerNames={!namesSkipped} />
                </div>
                <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]"
                  onClick={() => setRawEdit(e => ({ ...e, [f.key]: true }))}>编辑原文</button>
              </div>
            ) : collapsed ? (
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
                  maxHeight: 10 * 18,
                  overflowY: 'auto',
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
            {editingRaw && (
              <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]"
                onClick={() => setRawEdit(e => ({ ...e, [f.key]: false }))}>返回渲染展示</button>
            )}
          </div>
        );
      })}

      {/* lines 字段：可增删单条的行列表（后端仍按字符串数组保存） */}
      {!loading && !loadError && def.fields.filter(f => f.kind === 'lines').map(f => {
        const rows = lineRows[f.key] || [];
        const changed = dirtyLines.includes(f.key);
        const dup = normalizeLines(rows).duplicates;
        const hasToken = targetType === 'project_outline' && rows.some(r => dramaTextHasToken(r));
        const editingRaw = hasToken && !!rawEdit[f.key];
        const showRendered = hasToken && !editingRaw;
        return (
          <div key={f.key} className="space-y-1.5">
            <div className="flex items-center gap-1.5 text-[11px] text-ink-500">
              <span>{f.label}</span>
              {f.required && <span style={{ color: 'rgb(var(--status-error-fg))' }}>*</span>}
              <span className="text-[10.5px]">共 {rows.length} 条</span>
              <span className="flex-1" />
              {changed && <span className="text-[10.5px]" style={{ color: 'rgb(var(--status-warn-fg))' }}>已改动</span>}
            </div>
            {showRendered ? (
              <div className="space-y-1" data-name-rendered-lines={f.key}>
                {rows.map((row, i) => (
                  <div key={i} className="input-base text-[12px] w-full whitespace-pre-wrap text-ink-600">
                    <DramaNameText text={row} names={namesState.data} fallbackSlots={fallbackNameSlots} useLedgerNames={!namesSkipped} />
                  </div>
                ))}
                <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]"
                  onClick={() => setRawEdit(e => ({ ...e, [f.key]: true }))}>编辑原文</button>
              </div>
            ) : rows.map((row, i) => (
              <div key={i} className="flex items-start gap-1.5">
                <textarea className="input text-[12px] flex-1" rows={autoRows(row, 1, 6)}
                  style={{ maxHeight: 6 * 18, overflowY: 'auto' }}
                  value={row}
                  onChange={e => setLineRows(prev => ({
                    ...prev, [f.key]: (prev[f.key] || []).map((r, j) => j === i ? e.target.value : r),
                  }))} />
                <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px] shrink-0"
                  onClick={() => setLineRows(prev => ({
                    ...prev, [f.key]: (prev[f.key] || []).filter((_, j) => j !== i),
                  }))}>删除</button>
              </div>
            ))}
            {!showRendered && (
              <div className="flex items-center gap-2">
                <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]"
                  onClick={() => setLineRows(prev => ({ ...prev, [f.key]: [...(prev[f.key] || []), ''] }))}>
                  新增一条
                </button>
                {dup > 0 && (
                  <span className="text-[10.5px]" style={{ color: 'rgb(var(--status-warn-fg))' }}>
                    有 {dup} 条重复，保存时会自动去重
                  </span>
                )}
              </div>
            )}
            {editingRaw && (
              <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]"
                onClick={() => setRawEdit(e => ({ ...e, [f.key]: false }))}>返回渲染展示</button>
            )}
          </div>
        );
      })}

      {/* 对象数组字段（如剧本分场）：逐项字段化，不甩 JSON */}
      {!loading && !loadError && def.fields.filter(f => f.kind === 'objectList').map(f => {
        const rows = lists[f.key] || [];
        const changed = dirtyLists.includes(f.key);
        return (
          <div key={f.key} className="space-y-2">
            <div className="flex items-center gap-1.5 text-[11px] text-ink-500">
              <span>{f.label}</span>
              {f.required && <span style={{ color: 'rgb(var(--status-error-fg))' }}>*</span>}
              {f.hint && <span className="text-[10.5px]">{f.hint}</span>}
              <span className="flex-1" />
              <span className="tabular-nums">{rows.length} 项</span>
              {changed && <span className="text-[10.5px]" style={{ color: 'rgb(var(--status-warn-fg))' }}>已改动</span>}
            </div>
            {rows.map((row, i) => (
              <div key={i} className="surface !p-2.5 space-y-1.5" style={{ borderRadius: 'var(--radius-sm)' }}>
                <div className="flex items-center gap-2 text-[11px] text-ink-500">
                  <span className="text-white tabular-nums">第 {i + 1} 项</span>
                  <span className="flex-1" />
                  <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]"
                    disabled={rows.length <= 1}
                    title={rows.length <= 1 ? '至少保留 1 项' : undefined}
                    onClick={() => setLists(prev => ({ ...prev, [f.key]: (prev[f.key] || []).filter((_, j) => j !== i) }))}>
                    删除
                  </button>
                </div>
                {(f.itemFields || []).map((it: ContentFieldDef) => {
                  const val = row[it.key];
                  const text = val == null ? '' : (Array.isArray(val) ? val.join('\n') : String(val));

                  // 资产引用：显示名字 + 下拉选择（按类型过滤）
                  if (it.kind === 'assetRef' || it.kind === 'assetRefs') {
                    const opts = assetOptions(assets, it.assetKind || '');
                    const ids = it.kind === 'assetRefs'
                      ? (Array.isArray(val) ? val.map(String) : (val == null || val === '' ? [] : [String(val)]))
                      : (val == null || val === '' ? [] : [String(val)]);
                    const ref = it.kind === 'assetRef' ? assetRefLabel(assets, val) : null;
                    return (
                      <div key={it.key} className="space-y-0.5">
                        <div className="text-[10.5px] text-ink-500">{it.label}</div>
                        {it.kind === 'assetRef' ? (
                          <select className="input text-[12px] w-full" value={ids[0] ?? ''}
                            onChange={e => setLists(prev => ({
                              ...prev,
                              [f.key]: (prev[f.key] || []).map((r, j) => j === i
                                ? { ...r, [it.key]: e.target.value === '' ? null : Number(e.target.value) } : r),
                            }))}>
                            <option value="">未选</option>
                            {opts.map(o => <option key={o.id} value={o.id}>{o.name}</option>)}
                            {!ref?.known && !ref?.empty && (
                              <option value={ids[0]}>{`#${ids[0]}（未加载到的资产）`}</option>
                            )}
                          </select>
                        ) : (
                          <div className="flex flex-wrap gap-2">
                            {opts.length === 0 && (
                              <span className="text-[10.5px] text-ink-500">没有可选的{it.assetKind === 'character' ? '角色' : '资产'}</span>
                            )}
                            {opts.map(o => {
                              const on = ids.includes(String(o.id));
                              return (
                                <label key={o.id} className="flex items-center gap-1 text-[11px] text-ink-600">
                                  <input type="checkbox" checked={on}
                                    onChange={e => setLists(prev => ({
                                      ...prev,
                                      [f.key]: (prev[f.key] || []).map((r, j) => {
                                        if (j !== i) return r;
                                        const cur = Array.isArray(r[it.key]) ? r[it.key].map(String) : [];
                                        const next = e.target.checked
                                          ? Array.from(new Set([...cur, String(o.id)]))
                                          : cur.filter((x: string) => x !== String(o.id));
                                        return { ...r, [it.key]: next.map(Number) };
                                      }),
                                    }))} />
                                  {o.name}
                                </label>
                              );
                            })}
                            {ids.filter(x => !opts.some(o => String(o.id) === x)).map(x => (
                              <span key={x} className="text-[10.5px] text-ink-500">#{x}（未加载到的资产）</span>
                            ))}
                          </div>
                        )}
                        {it.kind === 'assetRef' && !ref?.empty && (
                          <div className="text-[10px] text-ink-500">ID {ids[0]}</div>
                        )}
                      </div>
                    );
                  }

                  return (
                    <div key={it.key} className="space-y-0.5">
                      <div className="text-[10.5px] text-ink-500">{it.label}</div>
                      {it.kind === 'longtext' ? (
                        <textarea className="input text-[12px] w-full" rows={estimateRows(text, 2, 12)}
                          value={text}
                          onChange={e => setLists(prev => ({
                            ...prev,
                            [f.key]: (prev[f.key] || []).map((r, j) => j === i ? { ...r, [it.key]: e.target.value } : r),
                          }))} />
                      ) : (
                        <textarea className="input text-[12px] w-full" rows={it.kind === 'lines' ? 2 : 1}
                          value={text}
                          onChange={e => setLists(prev => ({
                            ...prev,
                            [f.key]: (prev[f.key] || []).map((r, j) => j === i
                              ? { ...r, [it.key]: it.kind === 'lines' ? e.target.value.split('\n') : e.target.value }
                              : r),
                          }))} />
                      )}
                    </div>
                  );
                })}
              </div>
            ))}
            <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]"
              onClick={() => setLists(prev => ({ ...prev, [f.key]: [...(prev[f.key] || []), {}] }))}>
              新增一项
            </button>
          </div>
        );
      })}

      {/* 高级（原始 JSON）：未被字段覆盖的键，只读、默认收起，仅用于排查 */}
      {!loading && !loadError && (() => {
        const extra = uncoveredEntries(def, baseContent);
        if (!extra.length) return null;
        return (
          <div className="space-y-1">
            <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]"
              onClick={() => setShowAdvanced(v => !v)}>
              {showAdvanced ? '收起高级（原始 JSON）' : `高级（原始 JSON）· ${extra.length} 项未字段化`}
            </button>
            {showAdvanced && (
              <div className="surface !p-2.5 space-y-1" style={{ borderRadius: 'var(--radius-sm)' }}>
                <div className="text-[10.5px] text-ink-500">仅用于排查：这些键不会被改动，保存时原样保留。</div>
                <pre className="text-[10.5px] text-ink-600 whitespace-pre-wrap break-words max-h-[220px] overflow-auto">
                  {JSON.stringify(Object.fromEntries(extra.map(e => [e.path, e.value])), null, 2)}
                </pre>
              </div>
            )}
          </div>
        );
      })()}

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

      {/* 块底：只保留状态字样；主操作已在块头 */}
      <div className="flex items-center gap-2 flex-wrap text-[11px]">
        {dirty ? (
          <>
            <input className="input text-[11.5px] flex-1 min-w-[160px]" placeholder="修改说明（可选，显示在版本历史）"
              value={note} maxLength={512} onChange={e => setNote(e.target.value)} />
            <span className="text-ink-500">Ctrl/Cmd+Enter 保存</span>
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

/* ============================================================
   资产原位块（设定 + 角色卡描述）：「设定」Tab 与「资产」Tab 共用同一套，避免两处逻辑分叉
   ============================================================ */
export function DramaAssetInlineBlocks({ asset, push, onSaved }: {
  asset: any;
  push: Push;
  onSaved?: (resp: any) => void;
}) {
  const stateId = asset?.states?.[0]?.id ?? asset?.default_state_id ?? asset?.id;
  const stateFallback = asset?.states?.[0]?.id == null && asset?.default_state_id == null;
  return (
    <div className="space-y-3">
      <DramaInlineContent
        targetType="asset_profile" targetId={asset.id}
        label={`${asset.name || '未命名'} · 设定`}
        push={push} onSaved={onSaved} />
      <div style={{ borderTop: '1px solid rgb(var(--ink-300))' }} />
      <DramaInlineContent
        targetType="asset_state" targetId={stateId}
        label={`${asset.name || '未命名'} · 角色卡描述${stateFallback ? '（默认状态）' : ''}`}
        push={push} onSaved={onSaved} />
    </div>
  );
}
