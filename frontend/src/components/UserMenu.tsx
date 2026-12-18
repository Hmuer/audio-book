'use client';

import { useState } from 'react';
import { useAuth } from '@/components/AuthContext';
import { formatDate } from '@/lib/time';

export default function UserMenu() {
  const { user, logout } = useAuth();
  const [open, setOpen] = useState(false);
  const [showChangePwd, setShowChangePwd] = useState(false);

  if (!user) return null;

  return (
    <div className="relative">
      <button
        onClick={() => setOpen(o => !o)}
        className="chip border border-ink-300/70 hover:border-ink-400 flex items-center gap-2"
        title={user.username}
      >
        <span className="w-6 h-6 rounded-full bg-brand-500/30 text-brand-200 flex items-center justify-center text-xs font-bold">
          {user.username.slice(0, 1).toUpperCase()}
        </span>
        <span className="text-sm">{user.username}</span>
        <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" className={`text-ink-500 transition-transform duration-200 ${open ? 'rotate-180' : ''}`}><polyline points="6 9 12 15 18 9"/></svg>
      </button>

      {open && (
        <>
          {/* 点击外部关闭 */}
          <div className="fixed inset-0 z-10" onClick={() => setOpen(false)} />
          <div className="absolute right-0 mt-1 w-56 bg-ink-50 border border-ink-300/70 rounded-md shadow-xl z-20 overflow-hidden">
            <div className="px-4 py-3 border-b border-ink-300/60">
              <div className="text-sm font-medium">{user.username}</div>
              <div className="text-xs text-ink-500 mt-0.5">
                {user.created_at
                  ? `创建于 ${formatDate(user.created_at)}`
                  : ''}
              </div>
            </div>
            <button
              className="w-full text-left px-4 py-2 text-sm hover:bg-white/5 flex items-center gap-2.5"
              onClick={() => {
                setOpen(false);
                setShowChangePwd(true);
              }}
            >
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" className="opacity-70 shrink-0"><rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 018 0v4"/></svg>
              修改密码
            </button>
            <button
              className="w-full text-left px-4 py-2 text-sm text-red-300 hover:bg-red-500/10 flex items-center gap-2.5"
              onClick={async () => {
                setOpen(false);
                await logout();
              }}
            >
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" className="opacity-80 shrink-0"><path d="M9 21H5a2 2 0 01-2-2V5a2 2 0 012-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" y1="12" x2="9" y2="12"/></svg>
              退出登录
            </button>
          </div>
        </>
      )}

      {showChangePwd && (
        <ChangePasswordModal
          onClose={() => setShowChangePwd(false)}
        />
      )}
    </div>
  );
}

export function ChangePasswordModal({ onClose }: { onClose: () => void }) {
  const { user } = useAuth();
  const [oldPwd, setOldPwd] = useState('');
  const [newPwd, setNewPwd] = useState('');
  const [confirmPwd, setConfirmPwd] = useState('');
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [ok, setOk] = useState(false);

  const onSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setErr(null);
    if (newPwd.length < 6) {
      setErr('新密码至少 6 位');
      return;
    }
    if (newPwd !== confirmPwd) {
      setErr('两次输入的新密码不一致');
      return;
    }
    setBusy(true);
    try {
      // 动态导入避免循环依赖
      const { api } = await import('@/lib/api');
      await api.authChangePassword(oldPwd, newPwd);
      setOk(true);
      setTimeout(() => onClose(), 1500);
    } catch (e: any) {
      const msg = String(e?.message || e);
      // W326：先按 status 判断；文案匹配只做兜底（_fetch 已带 status）
      if (e?.status === 400 || (msg.includes('400') && msg.includes('原密码'))) {
        setErr('原密码不正确');
      } else if (e?.status === 401 || msg.includes('401') || msg.includes('登录')) {
        setErr('登录已失效，请重新登录');
        setTimeout(() => onClose(), 1500);
      } else {
        setErr(msg);
      }
    } finally {
      setBusy(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/70"
      onClick={onClose}
    >
      <div
        className="bg-ink-50 border border-ink-300/70 rounded-lg p-6 w-full max-w-sm"
        onClick={e => e.stopPropagation()}
      >
        <h3 className="text-lg font-semibold mb-1">修改密码</h3>
        <p className="text-xs text-ink-500 mb-4">当前账号：{user?.username}</p>

        {ok ? (
          <div className="text-center py-6" style={{ color: 'rgb(var(--status-success-fg))' }}>
            密码已修改，下次登录请使用新密码
          </div>
        ) : (
          <form onSubmit={onSubmit} className="space-y-3">
            <div>
              <label className="block text-sm text-ink-600 mb-1">原密码</label>
              <input
                type="password"
                value={oldPwd}
                onChange={e => setOldPwd(e.target.value)}
                autoFocus
                autoComplete="current-password"
                disabled={busy}
                className="input-base w-full"
              />
            </div>
            <div>
              <label className="block text-sm text-ink-600 mb-1">新密码（≥6 位）</label>
              <input
                type="password"
                value={newPwd}
                onChange={e => setNewPwd(e.target.value)}
                autoComplete="new-password"
                disabled={busy}
                className="input-base w-full"
              />
            </div>
            <div>
              <label className="block text-sm text-ink-600 mb-1">确认新密码</label>
              <input
                type="password"
                value={confirmPwd}
                onChange={e => setConfirmPwd(e.target.value)}
                autoComplete="new-password"
                disabled={busy}
                className="input-base w-full"
              />
            </div>

            {err && (
              <div className="text-sm text-red-300 bg-red-500/10 border border-red-500/20 rounded-lg px-3 py-2">
                {err}
              </div>
            )}

            <div className="flex gap-2 pt-2">
              <button
                type="button"
                onClick={onClose}
                disabled={busy}
                className="btn-ghost flex-1 justify-center"
              >
                取消
              </button>
              <button
                type="submit"
                disabled={busy || !oldPwd || !newPwd || !confirmPwd}
                className="btn-primary flex-1 justify-center"
              >
                {busy ? '提交中…' : '确认修改'}
              </button>
            </div>
          </form>
        )}
      </div>
    </div>
  );
}
