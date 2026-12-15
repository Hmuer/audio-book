'use client';

import { useCallback, useEffect, useMemo, useState } from 'react';
import { createPortal } from 'react-dom';
import { api, ContentApiError } from '@/lib/api';
import { formatDateTime } from '@/lib/time';
import {
  INVALIDATION_DECISIONS, buildContent, buildResolveBody, contentTypeDef, lastAiWriteAt,
  parseConflict, parseInvalidation, parseVersionList, planSaveRetry, sourceLabelOf, staleBadge,
  toFormValues, toneChipStyle,
  type ContentConflict, type ContentTypeDef, type InvalidationDecision, type InvalidationView,
} from '@/lib/drama';
import DramaContentVersionHistory from '@/components/DramaContentVersionHistory';

/* ============================================================
   统一内容编辑器（契约 §A / §B）
   七类内容共用一套界面：查看 / 编辑 / 保存 / 版本历史 / 回滚 / AI 最后写入时间 /
   待重生成徽标；保存冲突（409）弹「有人先改过」二选一；保存触发下游失效时弹三选一。
   ============================================================ */

interface Props {
  targetType: string;
  targetId: string;
  /** 界面上展示的对象名（如「第 3 集 · 剧本」） */
  title?: string;
  /** 追加到 PATCH 请求体的额外字段（如卷纲降级时的 volume_seq） */
  extraPatch?: Record<string, unknown>;
  onClose: () => void;
  /** 保存 / 回滚成功后回调（父组件刷新列表等） */
  onSaved?: (resp: any) => void;
  push: (kind: 'success' | 'error' | 'info', title: string, detail?: string) => void;
}

export default function DramaContentEditor({ targetType, targetId, title, extraPatch, onClose, onSaved, push }: Props) {
  const def: ContentTypeDef | null = useMemo(() => contentTypeDef(targetType), [targetType]);

  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState('');
  const [version, setVersion] = useState<number | null>(null);
  const [etag, setEtag] = useState('');
  const [source, setSource] = useState('');
  const [locked, setLocked] = useState(false);
  const [updatedAt, setUpdatedAt] = useState('');
  const [values, setValues] = useState<Record<string, string>>({});
  const [original, setOriginal] = useState<Record<string, string>>({});
  const [editNote, setEditNote] = useState('');
  const [lockOnSave, setLockOnSave] = useState(true);
  const [saving, setSaving] = useState(false);
  const [formError, setFormError] = useState('');
  const [aiWriteAt, setAiWriteAt] = useState('');
  const [stale, setStale] = useState<boolean | undefined>(undefined);
  // 版本历史刷新计数：保存/回滚后 +1，历史面板重新拉列表
  const [historyKey, setHistoryKey] = useState(0);
  const [showHistory, setShowHistory] = useState(false);

  // 冲突（409）与失效三选一
  const [conflict, setConflict] = useState<ContentConflict | null>(null);
  const [invalidation, setInvalidation] = useState<InvalidationView | null>(null);
  const [decision, setDecision] = useState<InvalidationDecision>('keep_all');
  const [selectedEps, setSelectedEps] = useState<string[]>([]);
  const [resolveNote, setResolveNote] = useState('');
  const [resolveBusy, setResolveBusy] = useState(false);
  const [resolveError, setResolveError] = useState('');

  const load = useCallback(async () => {
    setLoading(true); setLoadError('');
    try {
      const raw: any = await api.dramaContentGet(targetType, targetId);
      const content = raw?.content ?? {};
      if (def) {
        const v = toFormValues(def, content);
        setValues(v); setOriginal(v);
      }
      const n = Number(raw?.version);
      setVersion(Number.isFinite(n) ? n : null);
      setEtag(String(raw?.etag || ''));
      setSource(String(raw?.source || ''));
      setLocked(!!raw?.locked);
      setUpdatedAt(String(raw?.created_at || raw?.updated_at || ''));
      // 待重生成：只有后端明确给布尔才显示确定态，缺失一律「未知」
      setStale(typeof raw?.stale === 'boolean' ? raw.stale : undefined);
      // AI 最后写入时间：版本列表里 source=ai 的最新一条
      await refreshVersions();
    } catch (e: any) {
      setLoadError(String(e?.message || '读取内容失败'));
    } finally {
      setLoading(false);
    }
  }, [targetType, targetId, def]);

  useEffect(() => { void load(); }, [load]);

  const dirty = useMemo(
    () => Object.keys(values).some(k => (values[k] ?? '') !== (original[k] ?? '')),
    [values, original],
  );

  /**
   * 保存。forcedVersion 来自冲突体的 current_version（覆盖重试）或 422 后重读的当前版本。
   * 真实后端首次保存当前版本是 0，所以 expected_version 允许 0。
   */
  const save = async (forcedVersion?: number, retried = false) => {
    if (!def) return;
    const built = buildContent(def, values);
    if (!built.ok) { setFormError(built.error); return; }
    setFormError(''); setSaving(true);
    try {
      const expected = forcedVersion ?? version ?? 0;
      const resp: any = await api.dramaContentPatch(targetType, targetId, {
        expected_version: expected,
        content: built.content,
        edit_note: editNote.trim() || undefined,
        lock: lockOnSave,
        ...(extraPatch || {}),
      });
      const n = Number(resp?.version);
      setVersion(Number.isFinite(n) ? n : version);
      setEtag(String(resp?.etag || etag));
      setSource(String(resp?.source || 'human'));
      setLocked(!!resp?.locked);
      setOriginal({ ...values });
      setEditNote('');
      setConflict(null);
      push('success', '已保存为新版本', `v${resp?.version ?? '?'}`);
      // 保存成功 → 刷新版本历史（AI 最后写入时间与列表）
      setHistoryKey(k => k + 1);
      void refreshVersions();
      const inv = parseInvalidation(resp?.invalidation);
      if (inv && inv.pending) {
        setInvalidation(inv);
        setDecision('keep_all'); setSelectedEps([]); setResolveNote(''); setResolveError('');
      }
      onSaved?.(resp);
    } catch (e: any) {
      if (e instanceof ContentApiError) {
        const plan = planSaveRetry(e.body);
        if (plan.action === 'locked') {
          push('error', 'AI 已锁定，需人工解锁', '该内容已被锁定，自动重跑会覆盖人工稿；请先解锁再保存');
          return;
        }
        if (plan.action === 'conflict') {
          const c = parseConflict(e.body);
          if (c) { setConflict(c); return; }
        }
        if (plan.action === 'need_version' && !retried) {
          // 422：缺版本号 → 重读当前版本后自动重试一次
          try {
            const cur: any = await api.dramaContentGet(targetType, targetId);
            const curV = Number(cur?.version);
            if (Number.isFinite(curV)) {
              setVersion(curV);
              await save(curV, true);
              return;
            }
          } catch { /* 读不到就落到下面统一提示 */ }
          push('error', '保存失败', '缺少版本号，且无法读取当前版本；请刷新后重试');
          return;
        }
        push('error', '保存失败', plan.action === 'none' ? plan.message : String(e?.message || ''));
        return;
      }
      push('error', '保存失败', String(e?.message || ''));
    } finally {
      setSaving(false);
    }
  };

  /** 单独刷新版本列表（AI 最后写入时间） */
  const refreshVersions = async () => {
    try {
      const vs = await api.dramaContentVersions(targetType, targetId, 1, 20);
      setAiWriteAt(lastAiWriteAt(parseVersionList(vs).items));
    } catch { /* 历史读不到不影响保存结果 */ }
  };

  /** 冲突二选一：放弃我的改动 → 重新读取当前版本 */
  const discardMine = async () => {
    setConflict(null);
    await load();
    push('info', '已放弃本次改动', '已载入最新版本');
  };

  const resolve = async () => {
    if (!invalidation) return;
    const built = buildResolveBody(decision, selectedEps, resolveNote);
    if (!built.ok) { setResolveError(built.error); return; }
    setResolveError(''); setResolveBusy(true);
    try {
      const resp: any = await api.dramaResolveInvalidation(invalidation.id, built.body);
      const dropped = Array.isArray(resp?.discarded_episode_ids) ? resp.discarded_episode_ids.length : 0;
      push('success', '已处理失效', decision === 'keep_all'
        ? '下游产物全部保留'
        : `已作废 ${dropped} 集，产物需手动重新生成`);
      setInvalidation(null);
    } catch (e: any) {
      setResolveError(String(e?.message || '提交失败'));
    } finally {
      setResolveBusy(false);
    }
  };

  if (!def) {
    return createPortal(
      <div className="fixed inset-0 z-[70] flex items-center justify-center p-4"
        style={{ background: 'rgba(var(--color-black),0.6)' }} role="dialog" aria-modal="true">
        <div className="glass-panel p-5 max-w-[420px] w-full space-y-3">
          <div className="text-[13px] text-white">未知的内容类型：{targetType}</div>
          <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]" onClick={onClose}>关闭</button>
        </div>
      </div>,
      document.body,
    );
  }

  const src = source ? sourceLabelOf(source) : null;
  const srcStyle = src ? toneChipStyle(src.tone) : null;

  const body = (
    <div className="fixed inset-0 z-[70] flex items-center justify-center p-4"
      style={{ background: 'rgba(var(--color-black),0.6)' }}
      role="dialog" aria-modal="true" aria-label={`内容编辑：${def.label}`}
      onClick={onClose}>
      <div className="glass-panel w-full max-w-[880px] max-h-[88vh] flex flex-col overflow-hidden"
        onClick={e => e.stopPropagation()}>
        {/* 头部：类型 + 版本 + 来源 + 锁定 + 待重生成 + AI 最后写入 */}
        <div className="px-4 py-3 border-b border-ink-300/70 space-y-1.5">
          <div className="flex items-center gap-2 flex-wrap">
            <div className="text-[13px] font-semibold text-white">{def.label}</div>
            {title && <span className="text-[11px] text-ink-500">{title}</span>}
            <span className="flex-1" />
            <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]" onClick={() => setShowHistory(true)}>
              版本历史
            </button>
            <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]" onClick={onClose}>关闭</button>
          </div>
          <div className="flex items-center gap-2 flex-wrap text-[11px] text-ink-500">
            {version != null && <span className="tabular-nums">v{version}</span>}
            {src && srcStyle && (
              <span className="chip !py-0 !px-1.5 text-[10.5px] !h-[18px] !leading-[18px] align-middle"
                style={{ background: srcStyle.background, color: srcStyle.color }}>
                <span className="badge-dot" style={{ backgroundColor: srcStyle.color }} />
                {src.label}
              </span>
            )}
            {locked && <span className="chip !py-0 !px-1.5 text-[10.5px] !h-[18px] !leading-[18px] align-middle"
              style={{ background: toneChipStyle('cold').background, color: toneChipStyle('cold').color }}>已锁定</span>}
            {(() => {
              const b = staleBadge(stale);
              const tone = !b.determinate ? 'muted' : (stale ? 'warn' : 'ok');
              const st = toneChipStyle(tone as any);
              return (
                <span className="chip !py-0 !px-1.5 text-[10.5px] !h-[18px] !leading-[18px] align-middle"
                  style={{ background: st.background, color: st.color }}
                  title={b.determinate ? undefined : '后端未返回 stale 字段，显示未知'}>
                  <span className="badge-dot" style={{ backgroundColor: st.color }} />
                  {b.determinate ? b.label : `待重生成：${b.label}`}
                </span>
              );
            })()}
            <span>AI 最后写入：{aiWriteAt ? formatDateTime(aiWriteAt) : '—'}</span>
            {updatedAt && <span>· 更新于 {formatDateTime(updatedAt)}</span>}
          </div>
        </div>

        {/* 表单 */}
        <div className="flex-1 overflow-auto p-4 space-y-3">
          {loading && <div className="text-[12px] text-ink-500 py-10 text-center">读取内容…</div>}
          {!loading && loadError && (
            <div className="text-[12px] py-10 text-center" style={{ color: 'rgb(var(--status-error-fg))' }}>
              {loadError}
              <div className="mt-2">
                <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]" onClick={() => void load()}>重试</button>
              </div>
            </div>
          )}
          {!loading && !loadError && def.fields.map(f => (
            <div key={f.key} className="space-y-1">
              <label className="block text-[11px] text-ink-500">
                {f.label}{f.required && <span className="ml-0.5" style={{ color: 'rgb(var(--status-error-fg))' }}>*</span>}
                {f.hint && <span className="ml-1.5 text-[10.5px] text-ink-500">{f.hint}</span>}
              </label>
              {f.kind === 'text' ? (
                <input className="input text-[12.5px]" value={values[f.key] ?? ''}
                  onChange={e => setValues(v => ({ ...v, [f.key]: e.target.value }))} />
              ) : (
                <textarea
                  className="input text-[12.5px] w-full"
                  style={{ minHeight: f.kind === 'json' ? 120 : 76, fontFamily: f.kind === 'json' ? 'var(--font-mono, monospace)' : undefined }}
                  value={values[f.key] ?? ''}
                  onChange={e => setValues(v => ({ ...v, [f.key]: e.target.value }))} />
              )}
            </div>
          ))}
          {formError && (
            <div className="text-[11px]" style={{ color: 'rgb(var(--status-error-fg))' }}>{formError}</div>
          )}
        </div>

        {/* 底部：备注 + 锁定 + 保存 */}
        <div className="px-4 py-3 border-t border-ink-300/70 flex items-center gap-2 flex-wrap">
          <input className="input text-[12px] flex-1 min-w-[200px]" placeholder="修改说明（可选，显示在版本历史）"
            value={editNote} maxLength={512} onChange={e => setEditNote(e.target.value)} />
          <label className="flex items-center gap-1.5 text-[11px] text-ink-600">
            <input type="checkbox" checked={lockOnSave} onChange={e => setLockOnSave(e.target.checked)} />
            锁定（防止 AI 覆盖）
          </label>
          <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]" onClick={onClose}>取消</button>
          <button type="button" className="btn-primary !py-1.5 !px-3 text-[12px]"
            disabled={saving || loading || !dirty}
            onClick={() => void save()}>
            {saving ? '保存中…' : dirty ? '保存为新版本' : '未改动'}
          </button>
        </div>
      </div>
    </div>
  );

  return createPortal(
    <>
      {body}

      {/* 冲突：有人先改过（409，契约 B.3） */}
      {conflict && (
        <div className="fixed inset-0 z-[80] flex items-center justify-center p-4"
          style={{ background: 'rgba(var(--color-black),0.66)' }}
          role="dialog" aria-modal="true" aria-label="有人先改过"
          onClick={() => setConflict(null)}>
          <div className="glass-panel w-full max-w-[560px] p-4 space-y-3" onClick={e => e.stopPropagation()}>
            <div className="text-[13px] font-semibold text-white">
              {conflict.code === 'CONTENT_LOCKED' ? '该内容已被人工锁定' : '有人先改过'}
            </div>
            <div className="text-[12px] text-ink-600">{conflict.detail}</div>
            <div className="surface !p-3 space-y-1 text-[11.5px] text-ink-600" style={{ borderRadius: 'var(--radius-sm)' }}>
              <div>当前版本：v{conflict.currentVersion ?? '—'}</div>
              <div>当前内容哈希：{conflict.currentHash || '—'}</div>
              <div>更新时间：{conflict.currentUpdatedAt ? formatDateTime(conflict.currentUpdatedAt) : '—'}</div>
              <div className="pt-1 text-ink-500">
                我的改动：{Object.keys(values).filter(k => (values[k] ?? '') !== (original[k] ?? ''))
                  .map(k => def.fields.find(f => f.key === k)?.label || k).join('、') || '（无）'}
              </div>
            </div>
            <div className="text-[11px] text-ink-500">
              覆盖会以当前版本为基线生成新版本，别人刚保存的内容会被你的版本取代；放弃则丢弃你本次改动并载入最新版本。
            </div>
            <div className="flex items-center gap-2 justify-end">
              <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]" onClick={() => void discardMine()}>
                放弃我的改动
              </button>
              <button type="button" className="btn-primary !py-1 !px-3 text-[11px]"
                disabled={saving || conflict.currentVersion == null}
                onClick={() => void save(conflict.currentVersion ?? undefined, true)}>
                覆盖并生成新版本
              </button>
            </div>
          </div>
        </div>
      )}

      {/* 失效三选一（契约 A.5） */}
      {invalidation && (
        <div className="fixed inset-0 z-[80] flex items-center justify-center p-4"
          style={{ background: 'rgba(var(--color-black),0.66)' }}
          role="dialog" aria-modal="true" aria-label="下游失效处理"
          onClick={() => setInvalidation(null)}>
          <div className="glass-panel w-full max-w-[600px] p-4 space-y-3" onClick={e => e.stopPropagation()}>
            <div className="text-[13px] font-semibold text-white">内容已更新，下游怎么处理？</div>
            <div className="text-[12px] text-ink-600">
              受影响范围：{invalidation.episodeCount} 集 · {invalidation.shotCount} 个分镜产物
            </div>
            <div className="space-y-2">
              {INVALIDATION_DECISIONS.map(d => (
                <label key={d.key}
                  className="surface !p-2.5 flex items-start gap-2 cursor-pointer"
                  style={{ borderRadius: 'var(--radius-sm)' }}>
                  <input type="radio" name="invalidation-decision" className="mt-0.5"
                    checked={decision === d.key} onChange={() => setDecision(d.key)} />
                  <span className="min-w-0">
                    <span className="block text-[12px] text-white">
                      {d.label}
                      {d.key === 'discard_selected' && invalidation.episodeCount > 0
                        && `（${invalidation.episodeCount} 集可选）`}
                    </span>
                    <span className="block text-[11px] text-ink-500">{d.desc}</span>
                  </span>
                </label>
              ))}
            </div>

            {decision === 'discard_selected' && (
              <div className="surface !p-2.5 space-y-1.5" style={{ borderRadius: 'var(--radius-sm)' }}>
                <div className="text-[11px] text-ink-500">选择要作废的集（仅限本次受影响集）</div>
                <div className="flex flex-wrap gap-2">
                  {invalidation.episodeIds.map(id => (
                    <label key={id} className="flex items-center gap-1 text-[11px] text-ink-600">
                      <input type="checkbox" checked={selectedEps.includes(id)}
                        onChange={e => setSelectedEps(prev =>
                          e.target.checked ? [...prev, id] : prev.filter(x => x !== id))} />
                      {id}
                    </label>
                  ))}
                </div>
              </div>
            )}

            <input className="input text-[12px]" placeholder="处理说明（可选）"
              value={resolveNote} maxLength={512} onChange={e => setResolveNote(e.target.value)} />
            {resolveError && (
              <div className="text-[11px]" style={{ color: 'rgb(var(--status-error-fg))' }}>{resolveError}</div>
            )}
            <div className="flex items-center gap-2 justify-end">
              <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]" onClick={() => setInvalidation(null)}>
                稍后处理
              </button>
              <button type="button" className="btn-primary !py-1 !px-3 text-[11px]"
                disabled={resolveBusy} onClick={() => void resolve()}>
                {resolveBusy ? '提交中…' : '确认'}
              </button>
            </div>
          </div>
        </div>
      )}

      {showHistory && (
        <DramaContentVersionHistory
          key={historyKey}
          targetType={targetType} targetId={targetId} currentVersion={version}
          onClose={() => setShowHistory(false)}
          onRolledBack={(resp) => {
            void load();
            setHistoryKey(k => k + 1);
            const inv = parseInvalidation(resp?.invalidation);
            if (inv && inv.pending) {
              setInvalidation(inv);
              setDecision('keep_all'); setSelectedEps([]); setResolveNote(''); setResolveError('');
            }
            onSaved?.(resp);
          }}
          push={push} />
      )}
    </>,
    document.body,
  );
}
