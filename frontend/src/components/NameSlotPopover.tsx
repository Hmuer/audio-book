'use client';

import { useEffect, useRef, useState, type CSSProperties } from 'react';
import { createPortal } from 'react-dom';
import { api, errToLog } from '@/lib/api';
import { toneChipStyle } from '@/lib/inspiration';
import {
  NAMING_UNREADY_DESC, NAMING_UNREADY_TITLE,
  isNamingUnavailable, namingCandidatesOf, namingCandidateTags,
  type NamingCandidate, type NamingGenerateReq,
} from '@/lib/naming';
import {
  NAMING_SLOT_CANDIDATE_COUNT,
  slotKindOf, slotLockBody, slotRequirementText, slotToGenerateBody, slotWriteBody,
  type NameLedgerEntry, type NameSlotSpec,
} from '@/lib/placeholder';

/* ============================================================
   W400：占位符 chip 点击后的选名弹层
   - portal 到 body；桌面锚定 chip 的 popover，窄屏底部抽屉（限高内部滚动，不横向溢出）
   - 候选：POST /api/naming/generate（按槽位规格：gender/era 中文映射、tone 取合法值、count=8）
   - 选定 / 手填：PUT /api/naming/ledger/inspiration/<id>（action=write）
   - 锁定 / 解锁：同一 PUT 的 action=lock/unlock（后端 LedgerWriteReq 仍要求 kind）
   ============================================================ */

type ToastFn = (t: 'success' | 'error' | 'info', title: string, desc?: string) => void;

export interface SlotAnchor {
  left: number;
  top: number;
  right: number;
  bottom: number;
  width: number;
  height: number;
}

export interface SlotPopoverRequest {
  spec: NameSlotSpec;
  entry: NameLedgerEntry | null;
  anchor: SlotAnchor | null;
  narrow: boolean;
}

type FailureView = { unready: boolean; title: string; desc: string };

function errMsg(e: unknown): string {
  return String((errToLog(e) as any)?.message || e || '未知错误').replace(/^HTTP \d+:\s*/, '');
}

function failureViewOf(e: unknown, title: string): FailureView {
  if (isNamingUnavailable(e)) {
    return { unready: true, title: NAMING_UNREADY_TITLE, desc: NAMING_UNREADY_DESC };
  }
  return { unready: false, title, desc: errMsg(e) };
}

export default function NameSlotPopover({ ownerId, spec, entry, anchor, narrow, onClose, onEntry, push }: {
  ownerId: string | number;
  spec: NameSlotSpec;
  entry: NameLedgerEntry | null;
  anchor: SlotAnchor | null;
  narrow: boolean;
  onClose: () => void;
  onEntry: (entry: NameLedgerEntry) => void;
  push: ToastFn;
}) {
  const slot = String(spec.slot || '');
  const kind = slotKindOf(spec);
  const currentName = String(entry?.name ?? '').trim();
  const locked = !!entry?.locked;

  const [candidates, setCandidates] = useState<NamingCandidate[]>([]);
  const [candLoading, setCandLoading] = useState(true);
  const [candError, setCandError] = useState<FailureView | null>(null);
  const [seed, setSeed] = useState<number | string | undefined>(undefined);
  const [namingVersion, setNamingVersion] = useState('');
  const [manualName, setManualName] = useState('');
  const [actionBusy, setActionBusy] = useState('');
  const [actionError, setActionError] = useState('');

  const requestSeq = useRef(0);
  const actionSeq = useRef(0);
  const aliveRef = useRef(true);
  const toneVocabRef = useRef<string[] | undefined>(undefined);

  async function loadBatch(exclude: string[], toneVocab?: string[]) {
    if (!kind) {
      setCandLoading(false);
      setCandError({ unready: false, title: '槽位类型缺失', desc: '该槽位没有声明类型，无法生成候选；可直接手填名字。' });
      return;
    }
    const seq = ++requestSeq.current;
    setCandLoading(true);
    setCandError(null);
    try {
      const body = slotToGenerateBody(spec, {
        count: NAMING_SLOT_CANDIDATE_COUNT,
        exclude,
        toneVocab,
      });
      const resp = await api.namingGenerate(body as unknown as NamingGenerateReq);
      if (seq !== requestSeq.current || !aliveRef.current) return;
      setCandidates(namingCandidatesOf(resp));
      setSeed(typeof resp?.seed === 'number' || typeof resp?.seed === 'string' ? resp.seed : undefined);
      setNamingVersion(String(resp?.naming_version || ''));
    } catch (e) {
      if (seq !== requestSeq.current || !aliveRef.current) return;
      setCandError(failureViewOf(e, '候选生成失败'));
    } finally {
      if (seq === requestSeq.current && aliveRef.current) setCandLoading(false);
    }
  }

  // 打开即生成；先取 kinds 拿到该 kind 的 tone 词表（取不到就按槽位规格第一个 tone 发）
  useEffect(() => {
    aliveRef.current = true;
    let cancelled = false;
    const initialExclude = currentName ? [currentName] : [];
    (async () => {
      let toneVocab: string[] | undefined;
      try {
        const kd = await api.namingKinds();
        const meta = (Array.isArray(kd?.items) ? kd.items : []).find(k => k && k.kind === kind);
        const opt = meta?.filter_options && typeof meta.filter_options === 'object'
          ? (meta.filter_options as Record<string, unknown>).tone
          : undefined;
        if (Array.isArray(opt)) {
          const list = opt.map(x => String(x).trim()).filter(Boolean);
          if (list.length) toneVocab = list;
        }
      } catch { /* kinds 失败不阻塞候选；tone 按规格首个值发 */ }
      if (cancelled) return;
      toneVocabRef.current = toneVocab;
      await loadBatch(initialExclude, toneVocab);
    })();
    return () => {
      cancelled = true;
      aliveRef.current = false;
      requestSeq.current++;
      actionSeq.current++;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [slot]);

  // Esc 关闭
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !actionBusy) onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose, actionBusy]);

  const shuffle = () => {
    if (candLoading || actionBusy) return;
    const exclude = [...candidates.map(c => c.name), ...(currentName ? [currentName] : [])];
    void loadBatch(exclude, toneVocabRef.current);
  };

  async function saveName(name: string, opts: {
    tone?: string[];
    tags?: string[];
    source?: string;
  } = {}) {
    const seq = ++actionSeq.current;
    setActionBusy('__save');
    setActionError('');
    try {
      const body = slotWriteBody(spec, name, {
        source: opts.source || 'manual',
        tone: opts.tone,
        tags: opts.tags,
        seed: seed ?? null,
        naming_version: namingVersion || null,
      });
      const resp = await api.namingLedgerPut('inspiration', ownerId, body);
      if (seq !== actionSeq.current || !aliveRef.current) return;
      const saved = resp?.entry;
      if (!saved || typeof saved !== 'object' || typeof (saved as any).slot !== 'string') {
        throw new Error('台账响应缺少 entry，未能确认保存结果');
      }
      onEntry(saved as NameLedgerEntry);
      push('success', currentName ? '名字已更换' : '名字已选定', `${slot}：${String(saved.name || name).trim()}`);
      onClose();
    } catch (e) {
      if (seq !== actionSeq.current || !aliveRef.current) return;
      setActionError(errMsg(e));
    } finally {
      if (seq === actionSeq.current && aliveRef.current) setActionBusy('');
    }
  }

  const chooseCandidate = (c: NamingCandidate) => {
    if (locked || actionBusy || candLoading) return;
    void saveName(c.name, {
      tone: Array.isArray(c.tone) ? c.tone.map(x => String(x)) : [],
      tags: Array.isArray(c.tags) ? c.tags.map(x => String(x)) : [],
      source: 'manual',
    });
  };

  const useManual = () => {
    const name = manualName.trim();
    if (!name) {
      setActionError('请输入名字');
      return;
    }
    if (locked) {
      setActionError('当前名字已锁定，先解锁再更换');
      return;
    }
    void saveName(name, { source: 'manual' });
  };

  const toggleLock = async () => {
    if (!entry || !currentName || actionBusy) return;
    const seq = ++actionSeq.current;
    const nextLocked = !locked;
    setActionBusy('__lock');
    setActionError('');
    try {
      const resp = await api.namingLedgerPut('inspiration', ownerId, slotLockBody(spec, nextLocked));
      if (seq !== actionSeq.current || !aliveRef.current) return;
      const saved = resp?.entry;
      if (!saved || typeof saved !== 'object' || typeof (saved as any).slot !== 'string') {
        throw new Error('台账响应缺少 entry，未能确认锁定结果');
      }
      onEntry(saved as NameLedgerEntry);
      push('success', nextLocked ? '已锁定' : '已解锁', `${slot}：${String(saved.name || currentName).trim()}`);
    } catch (e) {
      if (seq !== actionSeq.current || !aliveRef.current) return;
      setActionError(errMsg(e));
    } finally {
      if (seq === actionSeq.current && aliveRef.current) setActionBusy('');
    }
  };

  if (typeof document === 'undefined') return null;

  const vw = typeof window !== 'undefined' ? window.innerWidth : 1440;
  const vh = typeof window !== 'undefined' ? window.innerHeight : 900;
  const isNarrow = narrow || !anchor || vw < 640;
  let desktopStyle: CSSProperties = {};
  if (!isNarrow && anchor) {
    const width = Math.min(440, Math.max(300, vw - 24));
    const left = Math.max(12, Math.min(anchor.left, Math.max(12, vw - width - 12)));
    const below = vh - anchor.bottom - 20;
    const above = anchor.top - 20;
    if (below < 320 && above > below) {
      desktopStyle = {
        position: 'fixed', left, bottom: vh - anchor.top + 8, width,
        maxHeight: Math.max(220, Math.min(above, vh - 24)),
      };
    } else {
      desktopStyle = {
        position: 'fixed', left, top: Math.min(anchor.bottom + 8, Math.max(12, vh - 240)), width,
        maxHeight: Math.max(220, Math.min(below, vh - 24)),
      };
    }
  }
  const panelStyle: CSSProperties = isNarrow
    ? { background: 'rgb(var(--ink-100))', borderTop: '1px solid rgb(var(--ink-300))' }
    : {
      ...desktopStyle,
      background: 'rgb(var(--ink-100))',
      border: '1px solid rgb(var(--ink-300))',
      borderRadius: 'var(--radius-md)',
    };

  const content = (
    <>
      <div
        className="fixed inset-0 z-[85]"
        style={{ background: 'rgba(0,0,0,0.45)' }}
        onClick={onClose}
        aria-hidden="true"
      />
      <div
        role="dialog"
        aria-modal="true"
        aria-label={`选择名字 ${slot}`}
        data-name-popover
        data-slot={slot}
        className={isNarrow
          ? 'fixed inset-x-0 bottom-0 z-[86] max-h-[82vh] overflow-y-auto overscroll-contain rounded-t-2xl px-4 pt-4 pb-5 space-y-3 shadow-[0_-20px_50px_-16px_rgba(0,0,0,0.85)]'
          : 'fixed z-[86] overflow-y-auto overscroll-contain p-4 space-y-3 shadow-[0_20px_50px_-16px_rgba(0,0,0,0.85)]'}
        style={panelStyle}
        onClick={e => e.stopPropagation()}
      >
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0">
            <div className="text-[13px] font-semibold text-white">选择名字</div>
            <div className="mt-0.5 text-[11px] text-ink-500 break-words" data-slot-requirement>
              {slotRequirementText(spec)}
            </div>
          </div>
          <button type="button" className="btn-ghost !py-1 !px-2 text-[11px] shrink-0" onClick={onClose} aria-label="关闭选名弹层">
            关闭
          </button>
        </div>

        <div className="flex items-center gap-2 flex-wrap text-[12px]">
          <span className="text-ink-500">当前：</span>
          {currentName
            ? <span className="font-medium text-white break-all" data-slot-current>{currentName}</span>
            : <span className="text-ink-500" data-slot-current>未命名</span>}
          {currentName && locked && (
            <span className="chip !px-1.5 !py-0.5 text-[10px]"
              style={{ background: 'rgba(var(--status-warn-bg),0.14)', color: 'rgb(var(--status-warn-fg))' }}>
              已锁定
            </span>
          )}
          {currentName && (
            <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]"
              onClick={() => { void toggleLock(); }}
              disabled={!!actionBusy}
              title={locked ? '解锁后才能更换名字' : '锁定后后端会拒绝更换，需先解锁'}
              data-slot-lock>
              {actionBusy === '__lock' ? (locked ? '解锁中…' : '锁定中…') : (locked ? '解锁' : '锁定')}
            </button>
          )}
        </div>

        {actionError && (
          <div className="text-[11.5px] break-words" role="alert" style={{ color: 'rgb(var(--status-error-fg))' }} data-slot-error>
            {actionError}
          </div>
        )}

        <div className="flex items-center justify-between gap-2">
          <span className="text-[12px] text-ink-500">候选</span>
          <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]"
            onClick={shuffle} disabled={candLoading || !!actionBusy} data-slot-shuffle>
            {candLoading ? '生成中…' : '换一批'}
          </button>
        </div>

        {locked && (
          <div className="text-[11px] text-ink-500" data-slot-locked-hint>当前名字已锁定，解锁后才能更换。</div>
        )}

        {candLoading && candidates.length === 0 ? (
          <div className="grid grid-cols-2 gap-2" aria-busy="true" data-slot-cand-loading>
            {Array.from({ length: 4 }).map((_, i) => (
              <div key={i} className="rounded-md border border-ink-300 p-2.5 space-y-1.5">
                <div className="skeleton h-5 w-20" />
                <div className="skeleton h-3 w-24" />
                <div className="skeleton h-6 w-full" />
              </div>
            ))}
          </div>
        ) : candError ? (
          <div className="rounded-md border px-3 py-2.5 text-[12px]"
            style={{ borderColor: 'rgba(var(--status-error-bg),0.4)', background: 'rgba(var(--status-error-bg),0.08)' }}
            data-slot-cand-error data-unready={candError.unready ? 'true' : 'false'}>
            <div className="font-medium text-ink-700">{candError.title}</div>
            <div className="mt-0.5 text-[11px] text-ink-500 break-words">{candError.desc}</div>
            <button type="button" className="btn-ghost !py-1 !px-2 text-[11px] mt-2"
              onClick={() => { void loadBatch(currentName ? [currentName] : [], toneVocabRef.current); }} data-slot-cand-retry>
              重试
            </button>
          </div>
        ) : candidates.length === 0 ? (
          <div className="rounded-md border border-ink-300 px-3 py-3 text-center text-[12px] text-ink-500" data-slot-cand-empty>
            没有更多候选了，可以换一批或直接手填名字。
          </div>
        ) : (
          <div className="grid grid-cols-2 gap-2" data-slot-candidates>
            {candidates.map(c => {
              const tags = namingCandidateTags(c);
              const busy = actionBusy === '__save';
              return (
                <div key={c.name} data-slot-candidate={c.name}
                  className="flex min-w-0 flex-col gap-1 rounded-md border border-ink-300 bg-ink-100 p-2.5">
                  <div className="text-[15px] font-semibold text-white break-all leading-tight">{c.name}</div>
                  {c.pinyin && <div className="text-[10.5px] text-ink-500 break-words">{c.pinyin}</div>}
                  {tags.length > 0 && (
                    <div className="flex flex-wrap gap-1">
                      {tags.map(t => {
                        const st = toneChipStyle('muted');
                        return <span key={t} className="chip !px-1.5 !py-0.5 text-[10px]" style={st}>{t}</span>;
                      })}
                    </div>
                  )}
                  <button type="button" className="btn-ghost !py-1 !px-2 text-[11px] mt-auto"
                    onClick={() => chooseCandidate(c)}
                    disabled={locked || !!actionBusy || candLoading}
                    title={locked ? '已锁定，先解锁再换名' : '选定这个名字'}
                    data-slot-choose={c.name}>
                    {busy ? '保存中…' : '选定'}
                  </button>
                </div>
              );
            })}
          </div>
        )}

        <div className="space-y-1.5 border-t border-ink-300/60 pt-2.5">
          <div className="text-[12px] text-ink-500">手填新名</div>
          <div className="flex items-center gap-2">
            <input
              type="text"
              className="input-base !py-1.5 !px-2.5 text-[12px] flex-1 min-w-0"
              value={manualName}
              maxLength={64}
              placeholder="输入名字"
              onChange={e => setManualName(e.target.value)}
              onKeyDown={e => { if (e.key === 'Enter') { e.preventDefault(); useManual(); } }}
              disabled={!!actionBusy}
              aria-label="手填名字"
              data-slot-manual-input
            />
            <button type="button" className="btn-primary !py-1 !px-3 text-[12px] shrink-0"
              onClick={useManual}
              disabled={locked || !!actionBusy || !manualName.trim()}
              title={locked ? '已锁定，先解锁再更换' : '把这个名字写进名称台账'}
              data-slot-manual-submit>
              {actionBusy === '__save' ? '保存中…' : '使用此名'}
            </button>
          </div>
          <div className="text-[10.5px] text-ink-500 leading-4">
            手填同样写入名称台账；不可用、重名或含非法字符时显示后端原因。
          </div>
        </div>
      </div>
    </>
  );

  return createPortal(content, document.body);
}
