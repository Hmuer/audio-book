'use client';

import { useEffect, useRef, useState } from 'react';
import { api } from '@/lib/api';
import { formatDateTime } from '@/lib/time';
import {
  issueChipMeta, parseShotQa, promptTabLabel, promptTabText, shotRegenConfirm, singleGenAction,
  toneChipStyle, type PromptTab, type ShotQaView,
} from '@/lib/drama';

/* ============================================================
   单镜质检 + 提示词 + 单张重出（行内展开，不弹全屏）
   - 只记录问题 → 人看 → 人决定：界面上没有任何「自动重跑」入口
   - 提示词：默认看「本次实际生效的稿」，可切 AI 稿 / 人工稿；文本框可直接编辑
   - 保存人工稿 → PUT /shots/{id}/prompt-override；清除 → 传 null 回到 AI 稿
   - 单张重出 → POST /shots/{id}/regenerate-image，二次确认写明计费/用哪份稿/不影响其它镜
   ============================================================ */

type Push = (kind: 'success' | 'error' | 'info', title: string, detail?: string) => void;

interface Props {
  shot: Record<string, any>;
  push: Push;
  /** 轮询用：重新拉本集数据 */
  onReload?: () => Promise<any> | void;
  onSaved?: () => void;
}

export default function DramaShotQaPanel({ shot, push, onReload, onSaved }: Props) {
  const view: ShotQaView = parseShotQa(shot);
  const [tab, setTab] = useState<PromptTab>('effective');
  const [draft, setDraft] = useState(view.override || view.effective || '');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [confirmRegen, setConfirmRegen] = useState(false);
  const [regenBusy, setRegenBusy] = useState(false);
  const startRef = useRef('');

  // 镜数据变化（父组件刷新）时同步草稿
  useEffect(() => {
    setDraft(view.override || view.effective || '');
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [shot?.id, shot?.image_prompt_override, shot?.image_prompt_effective, shot?.image_prompt]);

  const dirty = draft !== (view.override || view.effective || '');

  const saveOverride = async (value: string | null) => {
    setSaving(true); setError('');
    try {
      await api.dramaShotPromptOverride(Number(shot.id), value);
      push('success', value == null ? '已清除人工稿' : '已保存人工稿',
        value == null ? '已回到 AI 稿' : '下次出图按人工稿生效');
      onSaved?.();
      onReload?.();
    } catch (e: any) {
      // 接口未上线 / 字段缺失：明确报错，不静默
      setError(String(e?.detail || e?.message || '保存失败'));
    } finally {
      setSaving(false);
    }
  };

  const submitRegen = async () => {
    setRegenBusy(true); setError('');
    startRef.current = `${shot.image_status}:${shot.image_seed ?? ''}`;
    try {
      await api.dramaRegenShotImage(Number(shot.id));
      setConfirmRegen(false);
      push('info', '已提交单张重出', '生成中，完成后自动换图');
    } catch (e: any) {
      setError(String(e?.detail || e?.message || '提交失败'));
      setRegenBusy(false);
    }
  };

  // 轮询：状态/seed 变化即结束（原地换图，不整页刷新）
  useEffect(() => {
    if (!regenBusy) return;
    const now = `${shot.image_status}:${shot.image_seed ?? ''}`;
    if (now !== startRef.current) {
      setRegenBusy(false);
      if (shot.image_status === 'ready') push('success', '该镜已重出');
      else if (shot.image_status === 'failed') setError(String(shot.error || '重出失败'));
      return;
    }
    const t = setTimeout(() => { void onReload?.(); }, 4000);
    return () => clearTimeout(t);
  }, [regenBusy, shot.image_status, shot.image_seed, shot.error, onReload, push]);

  const hasImage = shot.image_status === 'ready' || shot.image_status === 'stale';

  return (
    <div className="surface !p-3 space-y-3" style={{ borderRadius: 'var(--radius-sm)' }}>
      {/* 问题原因 */}
      <div className="space-y-1.5">
        <div className="flex items-center gap-2 flex-wrap text-[11.5px]">
          <span className="text-white">第 {shot.idx} 镜 · 质检</span>
          {view.unknown && <span className="text-ink-500">（后端未返回质检结果，显示未知）</span>}
          {view.gateAt && <span className="text-ink-500">场景闸门 {formatDateTime(view.gateAt)}</span>}
          {view.qaAt && <span className="text-ink-500">图像质检 {formatDateTime(view.qaAt)}</span>}
          <span className="text-ink-500">模板版本 {view.promptVersion}</span>
        </div>
        {view.issues.length === 0 ? (
          <div className="text-[11.5px] text-ink-500">{view.unknown ? '未知' : '未发现问题'}</div>
        ) : (
          <ul className="space-y-1">
            {view.issues.map((it, i) => {
              const meta = issueChipMeta(it.kind);
              const st = toneChipStyle(meta.tone);
              return (
                <li key={i} className="text-[11.5px] text-ink-600 flex items-start gap-1.5">
                  <span className="chip !py-0 !px-1.5 text-[10px] !h-[18px] !leading-[18px] align-middle shrink-0"
                    style={{ background: st.background, color: st.color }}>
                    <span className="badge-dot" style={{ backgroundColor: st.color }} />
                    {meta.label}
                  </span>
                  <span className="min-w-0 break-words">
                    {it.rule && <span className="text-ink-500">{it.rule}：</span>}
                    {it.text || '（无原因原文）'}
                  </span>
                </li>
              );
            })}
          </ul>
        )}
      </div>

      {/* 提示词区 */}
      <div className="space-y-1.5">
        <div className="flex items-center gap-1.5 flex-wrap text-[11px]">
          {(['effective', 'ai', 'override'] as PromptTab[]).map(t => (
            <button key={t} type="button"
              className={`btn-ghost !py-0.5 !px-2 text-[10.5px] ${tab === t ? 'chip-soft' : ''}`}
              onClick={() => { setTab(t); setDraft(promptTabText(view, t) || draft); }}>
              {promptTabLabel(t)}
            </button>
          ))}
          <span className="flex-1" />
          {view.overrideActive
            ? <span className="text-[10.5px]" style={{ color: 'rgb(var(--status-warn-fg))' }}>人工稿生效</span>
            : <span className="text-[10.5px] text-ink-500">当前用 AI 稿</span>}
          {view.promptUnknown && <span className="text-[10.5px] text-ink-500">（后端未返回提示词字段）</span>}
        </div>

        <textarea className="input text-[12px] w-full" rows={6}
          value={draft}
          onChange={e => setDraft(e.target.value)}
          onKeyDown={e => {
            if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') { e.preventDefault(); void saveOverride(draft); }
          }}
          placeholder="直接改这段提示词，保存后作为人工稿生效" />

        <div className="flex items-center gap-2 flex-wrap text-[11px]">
          <span className="text-ink-500">Ctrl/Cmd+Enter 保存</span>
          <span className="flex-1" />
          <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]"
            disabled={saving || !view.overrideActive}
            title={view.overrideActive ? undefined : '当前没有人工稿'}
            onClick={() => void saveOverride(null)}>
            清除人工稿（回到 AI 稿）
          </button>
          <button type="button" className="btn-primary !py-0.5 !px-2.5 text-[10.5px]"
            disabled={saving || !dirty}
            onClick={() => void saveOverride(draft)}>
            {saving ? '保存中…' : '保存人工稿'}
          </button>
        </div>
        {error && (
          <div className="text-[11px]" style={{ color: 'rgb(var(--status-error-fg))' }}>{error}</div>
        )}
      </div>

      {/* 单张重出（人工决定；界面上没有自动重跑入口） */}
      <div className="space-y-1.5">
        <div className="flex items-center gap-2 flex-wrap">
          <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]"
            disabled={regenBusy} onClick={() => setConfirmRegen(true)}>
            {regenBusy ? '生成中…' : singleGenAction(hasImage, '这一镜的分镜图').label}
          </button>
          <span className="text-[10.5px] text-ink-500">只重出这一镜，由你决定何时重出</span>
        </div>
        {confirmRegen && (
          <div className="surface !p-2.5 space-y-1.5" style={{ borderRadius: 'var(--radius-sm)' }}>
            <div className="text-[11.5px] text-white">确认重出第 {shot.idx} 镜？</div>
            <div className="text-[10.5px] text-ink-600">{shotRegenConfirm(view.overrideActive)}</div>
            <div className="flex items-center gap-2 justify-end">
              <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]"
                onClick={() => setConfirmRegen(false)}>取消</button>
              <button type="button" className="btn-primary !py-0.5 !px-2.5 text-[10.5px]"
                disabled={regenBusy} onClick={() => void submitRegen()}>确认重出</button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
