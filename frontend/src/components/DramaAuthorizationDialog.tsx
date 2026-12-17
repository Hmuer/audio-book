'use client';

/**
 * 授权留痕弹窗（W316）：花钱 / 绕过闸门的动作先问「原因类型 + 具体理由」。
 *
 * 规格 §5.1：标题说动作、正文说后果、原因类型下拉默认空、理由单行 ≤200 带 0/200、
 * 两处都通过校验才允许提交、错误写在按钮下方、提交中禁用、失败不关闭不丢输入。
 */

import { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  ACTION_META, AUTH_REASON_MAX, REASON_CODES, validateReason,
  type AuthActionId,
} from '@/lib/dramaAuth';

export interface AuthDialogProps {
  open: boolean;
  action: AuthActionId;
  /** 标题：直接说动作（例如「解除项目冻结？」） */
  title: string;
  /** 正文：先说后果再说理由 */
  consequence?: string;
  /** 将影响什么（批量时写「将影响 N 项」） */
  target?: string;
  confirmText?: string;
  danger?: boolean;
  submitting?: boolean;
  /** 服务端 422/403 等错误（保持弹窗打开） */
  serverError?: string;
  onCancel: () => void;
  onSubmit: (payload: { reason_code: string; reason_text: string }) => void;
}

export default function DramaAuthorizationDialog({
  open, action, title, consequence, target, confirmText = '确认',
  danger, submitting, serverError, onCancel, onSubmit,
}: AuthDialogProps) {
  const meta = ACTION_META[action] || { label: '人工操作', codes: [], placeholder: '例如：请写清楚原因' };
  const [code, setCode] = useState('');
  const [text, setText] = useState('');
  const [touched, setTouched] = useState(false);
  const inputRef = useRef<HTMLInputElement | null>(null);

  // 每次打开都是干净的：不预填、不记住上次
  useEffect(() => {
    if (open) { setCode(''); setText(''); setTouched(false); }
  }, [open, action]);

  const check = useMemo(() => validateReason(action, code, text), [action, code, text]);
  const len = text.length;

  if (!open || typeof document === 'undefined') return null;

  const showError = touched && !check.ok && text.length > 0;

  const submit = () => {
    setTouched(true);
    if (!check.ok || submitting) return;
    onSubmit({ reason_code: code.trim(), reason_text: text.trim() });
  };

  return createPortal(
    <div className="fixed inset-0 z-[82] grid place-items-center p-4" style={{ background: 'rgba(0,0,0,0.62)' }}
      onMouseDown={submitting ? undefined : onCancel}>
      <div className="bg-ink-100 border border-ink-300 w-full max-w-[460px] max-h-[calc(100vh-24px)] overflow-y-auto p-4 sm:p-5 animate-scale-in"
        style={{ borderRadius: 'var(--radius-lg)' }}
        role="dialog" aria-modal="true" aria-label={`${meta.label}授权理由`}
        onMouseDown={e => e.stopPropagation()}>
        <div className="text-[15px] font-semibold text-white break-words">{title}</div>
        {target && <div className="text-[11.5px] text-ink-500 mt-1 break-words">将影响：{target}</div>}
        {consequence && (
          <div className="text-[12.5px] text-ink-600 mt-2 leading-relaxed break-words">{consequence}</div>
        )}
        <div className="mt-3 text-[11px] leading-relaxed px-2.5 py-1.5"
          style={{ background: 'rgba(var(--status-warn-bg),0.10)', border: '1px solid rgba(var(--status-warn-bg),0.32)',
                   color: 'rgb(var(--status-warn-fg))', borderRadius: 'var(--radius-sm)' }}>
          该操作会留痕（记录时间、操作人、原因），不提供「以后都允许」。
        </div>

        <div className="mt-3 space-y-1">
          <label className="text-[11.5px] text-ink-600" htmlFor="auth-reason-code">原因类型</label>
          <select id="auth-reason-code" className="input !py-1.5 text-[12.5px] w-full"
            value={code} disabled={submitting}
            onChange={e => { setCode(e.target.value); setTouched(true); }}>
            <option value="">请选择原因类型</option>
            {REASON_CODES.filter(r => meta.codes.includes(r.code)).map(r => (
              <option key={r.code} value={r.code}>{r.label}</option>
            ))}
          </select>
        </div>

        <div className="mt-2.5 space-y-1">
          <div className="flex items-center justify-between gap-2">
            <label className="text-[11.5px] text-ink-600" htmlFor="auth-reason-text">具体理由</label>
            <span className="text-[10.5px] text-ink-500 tabular-nums">{len}/{AUTH_REASON_MAX}</span>
          </div>
          <input id="auth-reason-text" ref={inputRef} type="text" className="input !py-1.5 text-[12.5px] w-full"
            placeholder={meta.placeholder} maxLength={AUTH_REASON_MAX}
            value={text} disabled={submitting}
            onChange={e => { setText(e.target.value); setTouched(true); }} />
        </div>

        <div className="mt-4 flex items-center gap-2 flex-wrap">
          <div className="flex-1 min-w-0 text-[11px] leading-relaxed">
            {serverError
              ? <span style={{ color: 'rgb(var(--status-error-fg))' }}>{serverError}</span>
              : showError
                ? <span style={{ color: 'rgb(var(--status-error-fg))' }}>{check.error}</span>
                : <span className="text-ink-500">{'理由不会进入本地缓存，也不会显示在列表页'}</span>}
          </div>
          <button type="button" className="btn-ghost shrink-0" onClick={onCancel} disabled={submitting}>取消</button>
          <button type="button" className={`${danger ? 'btn-danger' : 'btn-primary'} shrink-0`}
            onClick={submit} disabled={!check.ok || submitting}>
            {submitting ? '提交中…' : confirmText}
          </button>
        </div>
      </div>
    </div>,
    document.body,
  );
}