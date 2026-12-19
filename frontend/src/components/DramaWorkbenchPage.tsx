'use client';

import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import OutlineTab, { AssetGroup } from '@/components/DramaOutlineTab';

import DramaVolumesPanel from '@/components/DramaVolumesPanel';
import DramaPromptPanel, { PromptSummary } from '@/components/DramaPromptPanel';
import DramaShotChips from '@/components/DramaShotChips';
import DramaSeasonOverview from '@/components/DramaSeasonOverview';
import DramaInlineContent, { DramaAssetInlineBlocks, hasInlineDirty } from '@/components/DramaInlineContent';
import DramaShotCandidates from '@/components/DramaShotCandidates';
import DramaShotQaPanel from '@/components/DramaShotQaPanel';
import DramaAuthorizationDialog from '@/components/DramaAuthorizationDialog';
import {
  api, errToLog, getToken,
  type DramaAsset, type DramaEpisode, type DramaScene, type DramaVoiceOption, type DramaEpisodeDetail, type DramaProjectDetail,
  type DramaShot, type DramaShotInput, type DramaStage, type DramaStatusResp,
  type DramaTask, type DramaUsageItem, type Voice, type DramaInspection,
  setFrozenListener,
} from '@/lib/api';
import { formatDateTime, relativeTime } from '@/lib/time';
import {
  AUTH_LIST_EMPTY, AUTH_LIST_NOT_READY, AUTH_LIST_TITLE,
  authErrorText, authListErrorText, authorizationRow,
  type AuthActionId, type AuthRequest,
} from '@/lib/dramaAuth';
import {
  STEPS, canRunStage, dramaErrInfo, episodeStatusMeta, explainConflict, fmtMoney,
  isBudgetExhausted, isShotDialogueFailed, isShotVideoReady, projectProgressPct, projectStatusMeta, shotStatusMeta,
  FROZEN_TIP, actionDisabled, assetLevelButtonLabel, assetStateRows, batchGenActions, cameraLabel, emotionLabel, filterIssueShots, genStateOf,
  frozenBannerText, issueChipMeta, parseBlockedReason, parseFrozen, parseStateRegen, shouldShowStateRows,
  stateConfirmText, stateRegenErrorText, stateRowModel, unfreezeConfirmText,
  parseQaSummary, parseShotQa, qaSummaryOf, shotsReadyRatio, singleGenAction, splitSceneDesc, stageLabel,
  stepStatusText,
  stageReachedIndex, taskStatusMeta, toneChipStyle, videoStatusMeta,
  isProjectStage, assetKindLabel, roleTypeLabel, sourceLabel, isFieldLocked, stageActionLabel,
  episodeDisplayTitle, episodeProgressMeta, overviewProgressLabel,
  STAGE_REQUIRES_LABEL, episodeFailureView, type EpisodeFailureView,
  GLOBAL_TABS, EPISODE_TABS, WORKSPACES, buildWorkbenchHash, resolvePromptView,
  takeCreationResult, type CreationSummary,
  type GlobalTabKey, type EpisodeTabKey, type WorkspaceKey,
  // W305：成片三态 + 分镜表对账
  QC_DOWNLOAD_BLOCKED, QC_STATUS_META, canDownloadByQc, expectedShotsOf, missingCountText,
  parseMissingItems, parsedZeroText, qcStatusMeta, qcStatusOfReport, shotMismatchText, shotParseState,
  type MissingItem, type QcStatus, type ShotParseState,
  // W308（R17）：终检结果 → 三态 + 历史未检 + 重新核验出路
  INSPECTION_STATE_LABEL, NO_REINSPECT_API_TEXT, REINSPECT_DONE, REINSPECT_HINT, REINSPECT_LABEL,
  inspectionView, type InspectionView,
} from '@/lib/drama';

/* ============================================================
   AI 漫剧 · 工作台（#/drama/:id）
   §5.3：步骤条 → 集选择器 → 状态横幅 → 阶段 Tab
   桌面左 2/3 内容 + 右 1/3 项目/成本/任务；移动端单栏 + 操作吸底
   ============================================================ */

function goto(hash: string) {
  if (typeof window !== 'undefined') window.location.hash = hash;
}
function errMsg(e: unknown): string {
  return dramaErrInfo(e).detail;
}
function notifyDramaRefreshed() {
  window.dispatchEvent(new CustomEvent('app:drama-refreshed'));
}

// ---------------- Toast ----------------
type Toast = { id: number; type: 'success' | 'error' | 'info'; title: string; desc?: string };
function useToasts() {
  const [items, setItems] = useState<Toast[]>([]);
  const push = useCallback((type: Toast['type'], title: string, desc?: string) => {
    const id = Date.now() + Math.random();
    setItems(x => [...x, { id, type, title, desc }]);
    setTimeout(() => setItems(x => x.filter(i => i.id !== id)), 4500);
  }, []);
  const tone = (t: Toast['type']) =>
    t === 'success' ? { b: 'var(--status-success-bg)', c: 'var(--status-success-fg)' }
      : t === 'error' ? { b: 'var(--status-error-bg)', c: 'var(--status-error-fg)' }
        : { b: 'var(--brand-500)', c: 'var(--brand-300)' };
  const view = (
    <div className="fixed right-5 bottom-5 z-[70] flex flex-col gap-2 w-[340px]">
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

// ---------------- 通用小组件 ----------------
function Chip({ label, tone, pulse, title }: { label: string; tone: Parameters<typeof toneChipStyle>[0]; pulse?: boolean; title?: string }) {
  const s = toneChipStyle(tone);
  return (
    <span className={`chip ${pulse ? 'animate-pulse-soft' : ''}`} style={{ background: s.background, color: s.color }} title={title}>
      <span className="badge-dot" style={{ backgroundColor: s.color }} />
      {label}
    </span>
  );
}

function Bar({ percent, indeterminate }: { percent: number; indeterminate?: boolean }) {
  return (
    <div className="progress-track">
      <div className={`progress-fill ${indeterminate ? 'animate-pulse-soft' : ''}`}
        style={{ width: indeterminate ? '38%' : `${Math.max(0, Math.min(100, percent))}%` }} />
    </div>
  );
}

/** 媒体（图片/音频/视频）需带鉴权头 → 取 Blob URL。key 变化时重新拉取并回收旧 URL。 */
function useMediaUrl(kind: 'shot-image' | 'shot-audio' | 'shot-video' | 'asset-image', id: number, key: string, enabled = true) {
  const [url, setUrl] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (!enabled) { setUrl(null); setFailed(false); return; }
    let alive = true;
    let created: string | null = null;
    setFailed(false);
    api.dramaMedia(kind, id)
      .then(u => {
        if (!alive) { URL.revokeObjectURL(u); return; }
        created = u;
        setUrl(u);
      })
      .catch(() => { if (alive) setFailed(true); });
    return () => {
      alive = false;
      if (created) URL.revokeObjectURL(created);
    };
    // key 里含状态/seed，重新生成后会自动重取
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [kind, id, key, enabled]);
  return { url, failed };
}

/** 分镜图（带失败占位与加载态；有图时点击打开大图预览） */
function ShotImage({ shot, aspect, onOpen }: { shot: DramaShot; aspect: string; onOpen?: () => void }) {
  const ready = shot.image_status === 'ready' || shot.image_status === 'stale';
  const { url, failed } = useMediaUrl('shot-image', shot.id, `${shot.image_status}:${shot.image_seed}`, ready);
  const box = aspect === '16:9' ? 'aspect-[16/9]' : 'aspect-[9/16]';
  if (!ready) {
    return (
      <div className={`${box} w-full grid place-items-center surface`} style={{ borderRadius: 'var(--radius-sm)' }}>
        <span className="text-[11px] text-ink-500">{shot.image_status === 'failed' ? '生成失败' : '未生成'}</span>
      </div>
    );
  }
  if (failed) {
    return (
      <div className={`${box} w-full grid place-items-center surface`} style={{ borderRadius: 'var(--radius-sm)' }}>
        <span className="text-[11px]" style={{ color: 'rgb(var(--status-error-fg))' }}>图片加载失败</span>
      </div>
    );
  }
  // 用 button 承载缩略图：Enter / Space 原生可打开，键盘可达
  return (
    <button type="button" onClick={onOpen} disabled={!url || !onOpen}
      aria-label={`查看第 ${shot.idx} 镜大图`}
      title={url ? '点击查看大图' : undefined}
      className={`${box} w-full overflow-hidden surface relative block p-0 border-0 text-left group focus-ring`}
      style={{ borderRadius: 'var(--radius-sm)', cursor: url && onOpen ? 'zoom-in' : 'default' }}>
      {url
        ? <img src={url} alt={`分镜 ${shot.idx}`} className="w-full h-full object-cover" />
        : <div className="skeleton w-full h-full" />}
      {shot.image_status === 'stale' && (
        <span className="absolute top-1.5 right-1.5 w-2.5 h-2.5 rounded-full"
          title="分镜表已改动，建议重新生成"
          style={{ background: 'rgb(var(--status-warn-dot))', boxShadow: '0 0 0 2px rgb(var(--ink-100))' }} />
      )}
      {url && onOpen && (
        <span className="pointer-events-none absolute inset-x-0 bottom-0 px-1.5 py-1 text-[9.5px] text-white opacity-0 group-hover:opacity-100 transition-opacity"
          style={{ background: 'rgba(0,0,0,0.55)' }}>查看大图</span>
      )}
    </button>
  );
}

/**
 * 分镜大图预览（lightbox）。
 * 关闭方式：点遮罩 / Esc / 右上角关闭按钮。竖图最大 90vh，移动端占满宽度。
 * 不做任何质量自动判定（每镜一次模型调用，本轮不做）。
 */
function ShotLightbox({ shot, onClose }: { shot: DramaShot | null; onClose: () => void }) {
  const ready = !!shot && (shot.image_status === 'ready' || shot.image_status === 'stale');
  const { url, failed } = useMediaUrl(
    'shot-image', shot?.id ?? 0, shot ? `${shot.image_status}:${shot.image_seed}` : '', ready,
  );

  useEffect(() => {
    if (!shot) return;
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [shot, onClose]);

  if (!shot || typeof document === 'undefined') return null;

  const status = shot.image_status === 'stale'
    ? { label: '建议重出', tone: 'warn' as const }
    : shot.image_status === 'failed'
      ? { label: '失败', tone: 'bad' as const }
      : { label: '已出图', tone: 'ok' as const };

  return createPortal(
    <div className="fixed inset-0 z-[90] grid place-items-center p-3 sm:p-6"
      style={{ background: 'rgba(0,0,0,0.82)' }}
      onMouseDown={onClose}
      role="dialog" aria-modal="true" aria-label={`第 ${shot.idx} 镜大图预览`}>
      <div className="relative flex flex-col items-center gap-2 max-w-full"
        onMouseDown={e => e.stopPropagation()}>
        <button type="button" onClick={onClose} aria-label="关闭大图"
          className="absolute -top-1 -right-1 z-10 w-7 h-7 grid place-items-center transition-all text-ink-700 hover:text-ink-900"
          style={{ background: 'rgb(var(--ink-100))', border: '1px solid rgb(var(--ink-300))', borderRadius: 'var(--radius-xs)' }}>
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><line x1="18" y1="6" x2="6" y2="18" /><line x1="6" y1="6" x2="18" y2="18" /></svg>
        </button>
        {failed ? (
          <div className="w-[min(92vw,420px)] h-40 grid place-items-center"
            style={{ background: 'rgb(var(--ink-100))', border: '1px solid rgb(var(--ink-300))', borderRadius: 'var(--radius-sm)' }}>
            <span className="text-[12px]" style={{ color: 'rgb(var(--status-error-fg))' }}>图片加载失败</span>
          </div>
        ) : url ? (
          <img src={url} alt={`分镜 ${shot.idx} 大图`}
            className="w-full sm:w-auto max-w-full max-h-[90vh] object-contain"
            style={{ borderRadius: 'var(--radius-sm)' }} />
        ) : (
          <div className="w-[min(92vw,420px)] h-60 skeleton" />
        )}
        <div className="flex items-center gap-2 flex-wrap justify-center">
          <span className="text-[12px] text-white tabular-nums">第 {shot.idx} 镜</span>
          <Chip label={status.label} tone={status.tone} />
          {shot.scene_no && <span className="text-[11px] text-ink-500 font-mono">{shot.scene_no}</span>}
        </div>
        {shot.scene_desc && (
          <div className="text-[11.5px] text-ink-600 max-w-[min(92vw,560px)] text-center leading-5 break-words">
            {shot.scene_desc}
          </div>
        )}
      </div>
    </div>,
    document.body
  );
}

/** 资产定妆图 */
function AssetImage({ asset, aspect }: { asset: DramaAsset; aspect: string }) {
  const ready = asset.status === 'imaged' && !!asset.image_path;
  const { url, failed } = useMediaUrl('asset-image', asset.id, `${asset.status}:${asset.image_seed}`, ready);
  const box = aspect === '16:9' ? 'aspect-[16/9]' : 'aspect-[3/4]';
  if (!ready) {
    return (
      <div className={`${box} w-full grid place-items-center surface`} style={{ borderRadius: 'var(--radius-sm)' }}>
        <span className="text-[11px] text-ink-500">{asset.status === 'failed' ? '生成失败' : '未出图'}</span>
      </div>
    );
  }
  if (failed) {
    return (
      <div className={`${box} w-full grid place-items-center surface`} style={{ borderRadius: 'var(--radius-sm)' }}>
        <span className="text-[11px]" style={{ color: 'rgb(var(--status-error-fg))' }}>加载失败</span>
      </div>
    );
  }
  return (
    <div className={`${box} w-full overflow-hidden surface`} style={{ borderRadius: 'var(--radius-sm)' }}>
      {url ? <img src={url} alt={asset.name} className="w-full h-full object-cover" /> : <div className="skeleton w-full h-full" />}
    </div>
  );
}

/** 点击才签发 / 拉取的音频播放器（逐镜试听） */
function AudioOnce({ shotId, revision }: { shotId: number; revision: string }) {
  const [open, setOpen] = useState(false);
  const [url, setUrl] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState('');
  const ref = useRef<string | null>(null);

  useEffect(() => () => { if (ref.current) URL.revokeObjectURL(ref.current); }, []);
  useEffect(() => { setOpen(false); setUrl(null); setErr(''); }, [revision]);

  const load = async () => {
    setLoading(true); setErr('');
    try {
      const u = await api.dramaMedia('shot-audio', shotId);
      if (ref.current) URL.revokeObjectURL(ref.current);
      ref.current = u;
      setUrl(u);
      setOpen(true);
    } catch (e) {
      setErr(errMsg(e));
    } finally { setLoading(false); }
  };

  return (
    <div className="space-y-1.5">
      <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]"
        onClick={load} disabled={loading}>
        {loading ? '加载中…' : url ? '重新试听' : '试听'}
      </button>
      {err && <div className="text-[10.5px]" style={{ color: 'rgb(var(--status-error-fg))' }}>{err}</div>}
      {open && url && <audio src={url} controls className="w-full h-8" />}
    </div>
  );
}

/** W344：资产网格卡片 —— 只放缩略图 + 名称 + 状态；全部字段在弹窗里 */
function AssetTile({ asset, aspect, onOpen }: { asset: DramaAsset; aspect: string; onOpen: () => void }) {
  const ready = asset.status === 'imaged' && !!asset.image_path;
  const { url, failed } = useMediaUrl('asset-image', asset.id, `${asset.status}:${asset.image_seed}`, ready);
  const box = aspect === '16:9' ? 'aspect-[16/9]' : 'aspect-[3/4]';
  return (
    <button type="button" onClick={onOpen} data-asset-tile={asset.id}
      className="glass-panel !p-2 text-left space-y-1.5 hover:border-ink-400 focus-ring"
      style={{ borderRadius: 'var(--radius-md)' }}>
      <div className={`${box} w-full overflow-hidden grid place-items-center surface`}
        style={{ borderRadius: 'var(--radius-sm)' }}>
        {!ready ? (
          <span className="text-[20px] font-semibold text-ink-500" aria-hidden>
            {(asset.name || '?').trim().slice(0, 1) || '?'}
          </span>
        ) : failed ? (
          <span className="text-[11px]" style={{ color: 'rgb(var(--status-error-fg))' }}>加载失败</span>
        ) : url ? (
          <img src={url} alt={asset.name} className="w-full h-full object-cover" />
        ) : (
          <div className="skeleton w-full h-full" />
        )}
      </div>
      <div className="text-[12px] text-white truncate" title={asset.name}>{asset.name || '（未命名）'}</div>
      <div className="flex items-center gap-1.5 min-w-0">
        <span className="text-[10.5px] text-ink-500 shrink-0">{assetKindLabel(asset.kind)}</span>
        <span className="text-[10.5px] shrink-0"
          style={{ color: ready ? 'rgb(var(--status-success-fg))' : (asset.status === 'failed' ? 'rgb(var(--status-error-fg))' : 'rgb(var(--ink-500))') }}>
          {ready ? '有图' : asset.status === 'failed' ? '失败' : '未出图'}
        </span>
      </div>
    </button>
  );
}

// ---------------- 确认弹窗（portal） ----------------
function ConfirmDialog({ open, title, desc, confirmText = '确认', danger, onConfirm, onCancel }: {
  open: boolean; title: string; desc?: string; confirmText?: string; danger?: boolean;
  onConfirm: () => void; onCancel: () => void;
}) {
  if (!open || typeof document === 'undefined') return null;
  return createPortal(
    <div className="fixed inset-0 z-[80] grid place-items-center p-4" style={{ background: 'rgba(0,0,0,0.6)' }}
      onMouseDown={onCancel}>
      <div className="bg-ink-100 border border-ink-300 w-full max-w-[420px] p-5 animate-scale-in"
        style={{ borderRadius: 'var(--radius-lg)' }} onMouseDown={e => e.stopPropagation()}>
        <div className="text-[15px] font-semibold text-white">{title}</div>
        {desc && <div className="text-[13px] text-ink-500 mt-2 leading-relaxed">{desc}</div>}
        <div className="flex justify-end gap-2 mt-5">
          <button className="btn-ghost" onClick={onCancel}>取消</button>
          <button className={danger ? 'btn-danger' : 'btn-primary'} onClick={onConfirm}>{confirmText}</button>
        </div>
      </div>
    </div>,
    document.body
  );
}

// ---------------- 步骤条 ----------------
function StepBar({ episode, videoActive, hasOutline, ctx }: {
  episode: DramaEpisode | null; videoActive: boolean; hasOutline: boolean;
  ctx: {
    assetsCount: number; imagedCount: number; shotsCount: number;
    shotsImaged: number; voicedCount: number;
  };
}) {
  // outline 是项目级：未生成时第一步为「当前」，其余全部未完成
  const reached = stageReachedIndex(episode?.status, hasOutline);
  // 当前步骤：还有下一阶段可做时 = reached+1；已全部完成则末步为完成
  const activeIdx = reached >= STEPS.length ? -1 : reached + 1;
  const gapPct = 100 / STEPS.length / 2;
  return (
    <div className="w-full overflow-x-auto pb-1">
      <div className="relative w-full min-w-[640px] pt-1">
        <div className="absolute top-[17px] h-px" style={{ left: `${gapPct}%`, right: `${gapPct}%`, background: 'rgb(var(--ink-300))' }} />
        <div className="relative grid" style={{ gridTemplateColumns: `repeat(${STEPS.length}, minmax(0, 1fr))` }}>
          {STEPS.map((s, i) => {
            const n = i + 1;
            const state = n <= reached ? 'done' : n === activeIdx ? 'active' : '';
            const isVideo = s.stage === 'video';
            return (
              <div key={s.stage} className="flex flex-col items-center gap-1.5 px-1">
                <div className={`step-dot ${state} ${state === 'active' ? 'animate-pulse-soft' : ''}`}
                  style={{ background: state === '' ? 'rgb(var(--ink-100))' : undefined }}>
                  {state === 'done'
                    ? <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="3" strokeLinecap="round" strokeLinejoin="round"><polyline points="20 6 9 17 4 12" /></svg>
                    : n}
                </div>
                <div className={`text-[10.5px] whitespace-nowrap ${state === 'active' ? 'text-white font-medium' : 'text-ink-500'}`}>
                  {s.label}
                </div>
                {(() => {
                  const st = stepStatusText(s.stage, { hasOutline, videoActive, ...ctx });
                  if (state === 'done') return null;
                  return (
                    <span className="chip !py-0.5 !px-1.5 text-[9.5px]" title={st.hint}
                      style={{
                        background: state === 'active' ? 'rgba(var(--status-info-bg),0.14)' : 'rgba(var(--status-muted-bg),0.14)',
                        color: state === 'active' ? 'rgb(var(--status-info-fg))' : 'rgb(var(--status-muted-fg))',
                      }}>
                      {st.label}
                    </span>
                  );
                })()}
              </div>
            );
          })}
        </div>
      </div>
    </div>
  );
}

/* ============================ 工作台主体 ============================ */
type TabKey = DramaStage;
const TABS: { key: TabKey; label: string }[] = STEPS.map(s => ({ key: s.stage, label: s.tab }));

/** 审计列表的三种状态（不变量：接口未就绪时不编数据） */
type AuthListState = {
  loading: boolean;
  items: ReturnType<typeof authorizationRow>[];
  /** 接口未就绪（404/501）：显性占位 */
  notReady: string;
  /** 其它读取失败：如实显示 */
  error: string;
};

export default function DramaWorkbenchPage({ id, vol, ep, stage, globalTab }: {
  id: string;
  /** URL 回位：卷号 / 集号 / 集内阶段 / 全局 Tab */
  vol?: number; ep?: number; stage?: string; globalTab?: string;
}) {
  const { push, view } = useToasts();
  const [project, setProject] = useState<DramaProjectDetail | null>(null);
  const [epDetail, setEpDetail] = useState<DramaEpisodeDetail | null>(null);
  const [status, setStatus] = useState<DramaStatusResp | null>(null);
  const [usage, setUsage] = useState<DramaUsageItem[]>([]);
  const [tasks, setTasks] = useState<DramaTask[]>([]);
  const [voices, setVoices] = useState<Voice[]>([]);
  // 旁白音色（speaker=0 的台词用）：来自 GET /api/drama/voices；不可用时只读展示
  const [narratorVoices, setNarratorVoices] = useState<DramaVoiceOption[]>([]);
  const [narratorUnavailable, setNarratorUnavailable] = useState(false);
  const [narratorSaving, setNarratorSaving] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [epLoading, setEpLoading] = useState(false);
  const [epId, setEpId] = useState<string>('');
  // W344：进入单集上下文时默认「剧本」；hash 指定了别的 stage 则以 hash 为准（深链接不打断）。
  // 全局工作区仍从大纲开始。
  const [tab, setTab] = useState<TabKey>(() => {
    const fromHash = EPISODE_TABS.some(t => t.key === stage) ? stage as TabKey : null;
    if (fromHash) return fromHash;
    return globalTab ? STEPS[0].stage : 'script';
  });
  // W344：本季集列表抽屉 / 顶栏全集下拉
  const [seasonListOpen, setSeasonListOpen] = useState(false);
  const [epMenuOpen, setEpMenuOpen] = useState(false);
  // 配音阶段开关（settings.DRAMA_TTS_ENABLED）：null = 还没读到，不臆测
  const [ttsEnabled, setTtsEnabled] = useState<boolean | null>(null);
  // W344：资产卡片弹窗（网格 → 弹窗看全部详情）
  const [assetModalId, setAssetModalId] = useState<number | null>(null);
  // 双工作区：全局（项目级）与单集制作；URL 带 globalTab 时落在全局工作区
  const [workspace, setWorkspace] = useState<WorkspaceKey>(globalTab ? 'global' : 'episode');
  const [gtab, setGtab] = useState<GlobalTabKey>(
    (GLOBAL_TABS.find(t => t.key === globalTab)?.key as GlobalTabKey) || 'outline');
  // 当前卷号（URL 回位；未指定时按集号由后端卷信息推算，这里先存 URL 值）
  const [volSeq, setVolSeq] = useState<number | undefined>(vol);
  const [busyStage, setBusyStage] = useState<DramaStage | null>(null);
  const [confirm, setConfirm] = useState<null | { title: string; desc?: string; danger?: boolean; confirmText: string; onConfirm: () => void }>(null);
  // W316 授权留痕：花钱 / 绕过闸门的动作先问「原因类型 + 具体理由」
  const [authReq, setAuthReq] = useState<AuthRequest | null>(null);
  const [authBusy, setAuthBusy] = useState(false);
  const [authError, setAuthError] = useState('');
  const [authListOpen, setAuthListOpen] = useState(false);
  const [authList, setAuthList] = useState<AuthListState>({ loading: false, items: [], notReady: '', error: '' });
  const [mobileActionOpen, setMobileActionOpen] = useState(false);
  const [lightboxShot, setLightboxShot] = useState<DramaShot | null>(null);
  const [promptOpenId, setPromptOpenId] = useState<number | null>(null);
  // 质检：只看有问题的镜 + 行内展开的镜
  // 项目冻结：本地状态 + 意外 PROJECT_FROZEN 的即时兜底
  const [frozenOverride, setFrozenOverride] = useState<{ reason: string } | null>(null);
  useEffect(() => {
    setFrozenListener((reason) => setFrozenOverride({ reason }));
    return () => setFrozenListener(null);
  }, []);
  // 冻结状态：项目字段优先；请求意外返回 PROJECT_FROZEN 时用 override 立刻显示。
  // 必须早于任何 tab 定义与提前 return（后面有闭包引用 frozen）。
  const frozenState = parseFrozen(project as any);
  const frozen = frozenState.frozen || !!frozenOverride;
  const frozenReason = frozenState.reason || frozenOverride?.reason || '';
  const frozenAt = frozenState.at;

  const [onlyIssues, setOnlyIssues] = useState(false);
  const [qaOpenId, setQaOpenId] = useState<number | null>(null);
  const [qaSummaryApi, setQaSummaryApi] = useState<ReturnType<typeof parseQaSummary>>(null);

  // 本集质检概览：优先后端 qa-summary，接口缺失时用分镜上的 image_qa 本地聚合。
  // hook 必须放在任何提前 return 之前，所以只依赖早声明的 epId / 刷新计数。
  const [qaReloadKey, setQaReloadKey] = useState(0);
  useEffect(() => {
    let on = true;
    if (!epId) { setQaSummaryApi(null); return; }
    api.dramaEpisodeQaSummary(epId)
      .then((raw: any) => { if (on) setQaSummaryApi(parseQaSummary(raw)); })
      .catch(() => { if (on) setQaSummaryApi(null); });
    return () => { on = false; };
  }, [epId, qaReloadKey]);

  // W308：终检结果（与下载闸门同源：GET /episodes/{id}/inspection）。
  // 不再用旧的 qa-report——闸门看 items 逐项 state，只看 overall.status 会与真实放行结果错位。
  const [inspection, setInspection] = useState<DramaInspection | null>(null);
  const [inspecting, setInspecting] = useState(false);
  const [inspError, setInspError] = useState('');
  const loadInspection = useCallback(async (targetEpId: string) => {
    if (!targetEpId) { setInspection(null); return null; }
    try {
      const r = await api.dramaInspection(targetEpId);
      setInspection(r);
      setInspError('');
      return r;
    } catch (e) {
      setInspection(null);
      setInspError(errMsg(e));
      return null;
    }
  }, []);
  useEffect(() => {
    let on = true;
    if (!epId) { setInspection(null); return; }
    api.dramaInspection(epId)
      .then(r => { if (on) { setInspection(r); setInspError(''); } })
      .catch(e => { if (on) { setInspection(null); setInspError(errMsg(e)); } });
    return () => { on = false; };
  }, [epId, epDetail?.status, epDetail?.video_status, qaReloadKey]);
  const inspView: InspectionView = inspectionView(inspection);
  /** 重新核验：走后端已有的 POST /inspect（免费、无副作用；不会生成报告） */
  const doReinspect = useCallback(async () => {
    if (!epId || inspecting) return;
    setInspecting(true);
    try {
      const r = await api.dramaInspect(epId);
      setInspection(r);
      setInspError('');
      push('info', REINSPECT_DONE, r?.legacy ? '该集为历史未检，仍按放行处理' : undefined);
    } catch (e) {
      push('error', '重新核验失败', errMsg(e));
    } finally {
      setInspecting(false);
    }
  }, [epId, inspecting, push]);

  // 出图候选 / blocked 放行面板：当前打开的镜
  const [candidateShot, setCandidateShot] = useState<DramaShot | null>(null);
  // 创建结果说明（画幅锁定 / 时长默认）：详情页创建后暂存，跳转过来读一次即清
  const [creation, setCreation] = useState<CreationSummary | null>(null);

  // ---- 分镜 HITL 编辑态 ----
  const [draftShots, setDraftShots] = useState<DramaShotInput[]>([]);
  const [shotsVersion, setShotsVersion] = useState(0);
  const [shotsDirty, setShotsDirty] = useState(false);
  const [savingShots, setSavingShots] = useState(false);

  // W305：分镜表对账（应有的镜数只认生成时快照，不读当前脚本）
  const sceneRows = Array.isArray(epDetail?.scenes_json) ? epDetail!.scenes_json! : [];
  const shotParse: ShotParseState = shotParseState(
    epDetail?.shots?.length ?? 0,
    epDetail?.scenes_snapshot,
    sceneRows.length,
  );

  const outline = project?.outline_json || null;
  const outlineRunning = useMemo(
    () => (project?.queue || []).some(x => x.stage === 'outline'),
    [project],
  );

  const runningTask = useMemo(() => {
    const q = project?.queue || [];
    return q.find(x => x.status === 'running') || q.find(x => x.status === 'queued') || null;
  }, [project]);
  const runningForThisEpisode = useMemo(() => {
    if (!runningTask) return null;
    return runningTask.episode_id && runningTask.episode_id === epId ? runningTask : null;
  }, [runningTask, epId]);
  const anyRunning = !!runningTask;

  /* ---------------- 数据加载 ---------------- */
  const loadProject = useCallback(async () => {
    const d = await api.dramaProject(id);
    setProject(d);
    return d;
  }, [id]);

  const loadEpisode = useCallback(async (targetEpId: string) => {
    if (!targetEpId) { setEpDetail(null); setDraftShots([]); return null; }
    setEpLoading(true);
    try {
      const d = await api.dramaEpisode(targetEpId);
      setEpDetail(d);
      setShotsVersion(Number(d.shots_version || 0));
      setDraftShots((d.shots || []).map(s => toShotInput(s)));
      setShotsDirty(false);
      return d;
    } finally { setEpLoading(false); }
  }, []);

  const loadSide = useCallback(async () => {
    const [u, t] = await Promise.all([
      api.dramaUsage(id).catch(() => ({ items: [] as DramaUsageItem[] })),
      api.dramaTasks(id, 1).catch(() => ({ items: [] as DramaTask[], total: 0, page: 1, page_size: 20 })),
    ]);
    setUsage(u.items || []);
    setTasks(t.items || []);
  }, [id]);

  /* ---------------- W316 授权留痕 ---------------- */
  const askAuth = useCallback((req: AuthRequest) => {
    setAuthError('');
    setAuthBusy(false);
    setAuthReq(req);
  }, []);

  const closeAuth = useCallback(() => {
    if (authBusy) return;
    setAuthReq(null);
    setAuthError('');
  }, [authBusy]);

  /** 弹窗提交：成功才关闭；失败保留弹窗与用户输入（规格 §5.1） */
  const submitAuth = useCallback(async (payload: { reason_code: string; reason_text: string }) => {
    if (!authReq || authBusy) return;
    setAuthBusy(true);
    setAuthError('');
    try {
      const r = await authReq.run(payload);
      const aid = Number((r as any)?.authorization_id) || 0;
      setAuthReq(null);
      if (aid) {
        push('success', `已执行并记录（#${aid}）`, '理由已写入授权记录');
      } else {
        // 后端还没返回记录号时不要谎称已记录
        push('success', '已执行', '后端未返回授权记录号（接口未上线时如此）');
      }
    } catch (e: any) {
      const status = Number(e?.status) || 0;
      const body = e?.body || { detail: e?.detail ?? e?.code };
      setAuthError(authErrorText(status, body, String(e?.detail || e?.message || '')));
    } finally {
      setAuthBusy(false);
    }
  }, [authReq, authBusy, push]);

  const loadAuthList = useCallback(async () => {
    setAuthList(prev => ({ ...prev, loading: true, notReady: '', error: '' }));
    try {
      const r = await api.dramaAuthorizations(id, 5);
      setAuthList({
        loading: false,
        items: (r.items || []).map((x: any) => authorizationRow(x)),
        notReady: '',
        error: '',
      });
    } catch (e: any) {
      const status = Number(e?.status) || 0;
      const text = authListErrorText(status, String(e?.detail || e?.message || ''));
      setAuthList({
        loading: false,
        items: [],
        notReady: status === 404 || status === 501 ? text : '',
        error: status === 404 || status === 501 ? '' : text,
      });
    }
  }, [id]);

  useEffect(() => {
    if (authListOpen) void loadAuthList();
  }, [authListOpen, loadAuthList]);

  const loadAll = useCallback(async () => {
    setError('');
    try {
      const [d, st] = await Promise.all([loadProject(), api.dramaStatus().catch(() => null)]);
      if (st) setStatus(st);
      const eps = d.episodes || [];
      // URL 回位优先：#/drama/:id/vol/:vol/ep/:idx → 按集号定位；
      // 瘦身后的项目详情只给 id/idx/title/status，足够定位到具体集
      let wanted = '';
      if (ep != null) {
        wanted = eps.find(e => e.idx === ep)?.id || '';
        if (!wanted) {
          // 集不在（分页未加载 / 已删）：按卷分页再找一次
          try {
            const page = await api.dramaEpisodes(id, { volume_seq: vol, offset: 0, limit: 200 });
            wanted = (page.items || []).find(e => e.idx === ep)?.id || '';
          } catch { /* 定位失败则回落首集 */ }
        }
      }
      if (!wanted) wanted = epId && eps.some(e => e.id === epId) ? epId : (eps[0]?.id || '');
      setEpId(wanted);
      await loadEpisode(wanted);
      loadSide();
    } catch (e) {
      setError(errMsg(e));
    } finally { setLoading(false); }
  }, [loadProject, loadEpisode, loadSide, epId]);

  // 创建说明：只在本项目首次进入时读一次（读后即清，避免刷新重复弹）
  useEffect(() => { setCreation(takeCreationResult(id)); }, [id]);

  // URL 的 stage → 集内阶段 Tab（仅接受已知阶段，非法值忽略）
  useEffect(() => {
    if (!stage) return;
    if (EPISODE_TABS.some(t => t.key === stage)) setTab(stage as TabKey);
  }, [stage]);

  useEffect(() => { setLoading(true); loadAll(); /* eslint-disable-next-line react-hooks/exhaustive-deps */ }, [id]);

  // 拉一次音色库（角色绑定音色用；失败不阻塞）
  useEffect(() => {
    api.voices().then(setVoices).catch(() => { /* 音色库不可用时仅隐藏下拉 */ });
    // 旁白音色列表：为空或失败都降级为只读展示，不影响其它功能
    api.dramaVoices()
      .then(list => { setNarratorVoices(list); setNarratorUnavailable(list.length === 0); })
      .catch(() => { setNarratorVoices([]); setNarratorUnavailable(true); });
  }, []);

  // 有任务在跑时轮询刷新（4s）
  useEffect(() => {
    if (!anyRunning) return;
    const t = setInterval(() => {
      loadProject().catch(() => {});
      if (epId) loadEpisode(epId).catch(() => {});
    }, 4000);
    return () => clearInterval(t);
  }, [anyRunning, loadProject, loadEpisode, epId]);

  /** 写回地址栏（不触发路由重挂载）：刷新可回位 */
  const syncHash = useCallback((next: { vol?: number; ep?: number; stage?: string; globalTab?: string }) => {
    if (typeof window === 'undefined') return;
    const h = buildWorkbenchHash(id, next);
    if (window.location.hash !== h) {
      window.history.replaceState(null, '', h);
    }
  }, [id]);

  const switchEpisode = async (nextId: string) => {
    if (shotsDirty && !window.confirm('分镜表有未保存的修改，切换集会丢弃这些修改。继续？')) return;
    if (hasInlineDirty() && !window.confirm('有未保存的内容修改，切换集会丢弃这些修改。继续？')) return;
    setEpId(nextId);
    await loadEpisode(nextId);
    notifyDramaRefreshed();
  };

  /* ---------------- 阶段提交 ---------------- */
  const submitStage = useCallback(async (stage: DramaStage, opts?: { force?: boolean; auth?: Record<string, string> }) => {
    // outline 是项目级阶段，不需要集号；其余阶段必须有当前集
    const projectLevel = isProjectStage(stage);
    if (!projectLevel && !epId) { push('error', '请先创建一集'); return; }
    if (!projectLevel && shotsDirty) { push('error', '分镜表有未保存的修改', '请先保存分镜再执行该阶段'); return; }
    setBusyStage(stage);
    try {
      const r = await api.dramaStage(id, stage, projectLevel ? undefined : epId,
        { force: opts?.force, auth: opts?.auth });
      push('info', `已提交「${stageLabel(stage)}」`,
        r?.notice || '任务已入队，可在任务记录查看进度');
      await loadProject();
      if (epId && !projectLevel) await loadEpisode(epId);
      loadSide();
      notifyDramaRefreshed();
    } catch (e) {
      const info = dramaErrInfo(e);
      // W316：从授权弹窗发起的提交，错误一律抛回弹窗显示（弹窗不关闭、不丢输入）；
      // 页面直连的提交维持原提示。
      if (opts?.auth) throw e;
      if (info.status === 409) {
        push('error', '无法提交该阶段', explainConflict(info.detail));
        loadProject().catch(() => {});
      } else if (info.status === 422) {
        // 旧项目/未生成大纲：后端返回「请先生成大纲与设定」→ 引导到大纲 Tab。
        // W326：先按 code 判断（STAGE_PREREQUISITE_MISSING），文案匹配只做后端未上线时的兜底。
        if (info.code === 'STAGE_PREREQUISITE_MISSING') {
          setTab('outline');
          push('error', '请先生成大纲与设定', '大纲是项目级设定，生成后才能生成每集剧本');
        } else if (info.detail.includes('大纲')) {
          setTab('outline');
          push('error', '请先生成大纲与设定', '大纲是项目级设定，生成后才能生成每集剧本');
        } else {
          push('error', '依赖未满足', info.detail);
        }
      } else {
        push('error', `提交「${stageLabel(stage)}」失败`, info.detail);
      }
      loadProject().catch(() => {});
    } finally { setBusyStage(null); }
  }, [id, epId, shotsDirty, push, loadProject, loadEpisode, loadSide]);

  const addEpisode = async () => {
    try {
      const ep = await api.dramaAddEpisode(id);
      push('success', `已添加第 ${ep.idx} 集`);
      const d = await loadProject();
      const eps = d.episodes || [];
      const target = eps.find(e => e.id === ep.id)?.id || ep.id;
      setEpId(target);
      await loadEpisode(target);
      notifyDramaRefreshed();
    } catch (e) {
      push('error', '添加集失败', errMsg(e));
    }
  };

  /** 修改旁白音色：PATCH 项目；后端按「下次配音」读取，故提示下次生效 */
  const saveNarratorVoice = async (voiceId: string) => {
    if (!project) return;
    setNarratorSaving(true);
    try {
      // 选「使用默认音色」时传空串：后端消费侧 `or ""` 与 None 等价，交给自动兜底
      await api.dramaPatch(project.id, { narrator_voice_id: voiceId });
      push('success', '已保存，下次配音生效');
      await loadProject();
    } catch (e) {
      push('error', '保存旁白音色失败', errMsg(e));
      await loadProject().catch(() => {});
    } finally { setNarratorSaving(false); }
  };

  const unblock = () => {
    askAuth({
      action: 'budget_unblock',
      title: '解除预算熔断？',
      consequence: `本项目已花费 ${fmtMoney(project?.spent_cny)} / 预算 ${fmtMoney(project?.budget_cny)}。`
        + '解除后恢复生成入口，后续生成会继续产生费用。',
      confirmText: '解除',
      run: async payload => {
        const r = await api.dramaUnblock(id, payload);
        await loadAll();
        return r;
      },
    });
  };

  /* ---------------- 分镜 HITL ---------------- */
  const patchShotDraft = (idxInList: number, patch: Partial<DramaShotInput>) => {
    setDraftShots(prev => prev.map((s, i) => i === idxInList ? { ...s, ...patch } : s));
    setShotsDirty(true);
  };

  const saveShots = async () => {
    if (!epDetail) return;
    setSavingShots(true);
    try {
      await api.dramaPatchShots(epDetail.id, shotsVersion, draftShots.map((s, i) => ({ ...s, idx: i + 1 })));
      push('success', '分镜表已保存', '改动过的镜会在下次生成图/配音时优先重做');
      await loadEpisode(epDetail.id);
      await loadProject();
    } catch (e) {
      const info = dramaErrInfo(e);
      if (info.status === 409) {
        push('error', '保存冲突', explainConflict(info.detail));
        // 乐观锁冲突：拉取服务端最新版本，丢弃本地草稿
        await loadEpisode(epDetail.id);
      } else {
        push('error', '保存分镜失败', info.detail);
      }
    } finally { setSavingShots(false); }
  };

  /** 单镜重跑（花钱）：先问理由，再提交（W316） */
  const regen = (kind: 'image' | 'audio' | 'video', shot: DramaShot) => {
    const action: AuthActionId = kind === 'image'
      ? 'manual_rerun_image' : kind === 'video' ? 'manual_rerun_video' : 'manual_rerun_audio';
    const verb = kind === 'image' ? '重生成图' : kind === 'video' ? '重生成视频' : '重配音';
    askAuth({
      action,
      title: `重跑第 ${shot.idx} 镜（${verb}）？`,
      consequence: '会重新调用付费模型生成这一镜并产生费用；其它镜不受影响。',
      confirmText: '重跑',
      run: async payload => {
        const r = kind === 'image' ? await api.dramaRegenShotImage(shot.id, payload)
          : kind === 'audio' ? await api.dramaRegenShotAudio(shot.id, payload)
            : await api.dramaRegenShotVideo(shot.id, payload);
        push('info', `已提交第 ${shot.idx} 镜${verb}`);
        await loadProject();
        if (epDetail) await loadEpisode(epDetail.id);
        loadSide();
        return r;
      },
    });
  };

  const skipVideo = async (shot: DramaShot) => {
    try {
      await api.dramaSkipShotVideo(shot.id);
      push('success', `第 ${shot.idx} 镜已跳过视频`, '合成时将回退为静帧');
      if (epDetail) await loadEpisode(epDetail.id);
    } catch (e) {
      push('error', '跳过失败', errMsg(e));
    }
  };

  /* ---------------- W344：选集与设置的 hooks ----------------
     必须在下面任何「提前 return」（loading / 加载失败）之前，否则 hook 数量会随渲染变化（React #310）。 */
  const sortedEpisodes = useMemo(
    () => [...(project?.episodes || [])].sort((a, b) => a.idx - b.idx),
    [project],
  );

  const stepEpisode = useCallback(async (delta: number) => {
    const list = [...(project?.episodes || [])].sort((a, b) => a.idx - b.idx);
    if (!list.length) return;
    const at = Math.max(0, list.findIndex(e => e.id === epId));
    const next = list[Math.min(list.length - 1, Math.max(0, at + delta))];
    if (!next || next.id === epId) return;
    await switchEpisode(next.id);
    setVolSeq(undefined);            // 短式深链接 /ep/:idx 不带卷号
    syncHash({ ep: next.idx, stage: tab });
  }, [project, epId, switchEpisode, syncHash, tab]);

  // 键盘 ←/→ 切集：输入框 / 下拉 / 可编辑区域里不抢键；弹窗打开时不切
  useEffect(() => {
    if (workspace !== 'episode') return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      const t = e.target as HTMLElement | null;
      if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.tagName === 'SELECT' || t.isContentEditable)) return;
      if (typeof document !== 'undefined' && document.querySelector('[role="dialog"], [data-block-keys]')) return;
      e.preventDefault();
      void stepEpisode(e.key === 'ArrowLeft' ? -1 : 1);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [workspace, stepEpisode]);

  // 资产弹窗：ESC 关闭（弹窗内可滚动、可点遮罩关闭）
  useEffect(() => {
    if (assetModalId == null) return;
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setAssetModalId(null); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [assetModalId]);

  // 配音开关：读 settings 的 DRAMA_TTS_ENABLED；读不到就保持 null（不猜、不隐藏）
  useEffect(() => {
    let on = true;
    api.settingsGet().then((items: any) => {
      if (!on) return;
      const hit = (Array.isArray(items) ? items : []).find((x: any) => String(x?.key || x?.name || '') === 'DRAMA_TTS_ENABLED');
      if (!hit) { setTtsEnabled(null); return; }
      const v = hit.value ?? hit.current_value ?? hit.val;
      setTtsEnabled(typeof v === 'boolean' ? v : String(v).toLowerCase() === 'true');
    }).catch(() => { if (on) setTtsEnabled(null); });
    return () => { on = false; };
  }, []);

  /* ---------------- 渲染前判空 ---------------- */
  if (loading) {
    return (
      <div className="space-y-5">
        <div className="skeleton h-9 w-64" />
        <div className="skeleton h-6 w-2/3" />
        <div className="glass-panel p-5 space-y-3">{[1, 2, 3].map(i => <div key={i} className="skeleton h-6 w-full" />)}</div>
        <div className="glass-panel p-5 space-y-3">{[1, 2, 3, 4].map(i => <div key={i} className="skeleton h-10 w-full" />)}</div>
      </div>
    );
  }
  if (error || !project) {
    return (
      <div className="glass-panel p-10 text-center">
        <div className="text-[14px] text-ink-700 font-medium">漫剧项目加载失败</div>
        <div className="text-[12px] text-ink-500 mt-1 break-words">{error || '项目不存在或已被删除'}</div>
        <div className="mt-4 flex items-center justify-center gap-2">
          <button className="btn-ghost" onClick={() => { setLoading(true); loadAll(); }}>重试</button>
          <button className="btn-ghost" onClick={() => goto('#/drama')}>返回作品库</button>
        </div>
      </div>
    );
  }

  const episodes = project.episodes || [];
  // 项目详情已瘦身：currentEp 只有 id/idx/title/status/text_status/media_status，
  // synopsis / prev_summary / error / duration / video_status 一律读 epDetail（单集详情接口）
  const currentEp = episodes.find(e => e.id === epId) || null;
  const shots = epDetail?.shots || [];
  const epScenes: DramaScene[] = (epDetail?.scenes_json || []) as DramaScene[];
  const scriptMeta = epDetail?.script_json || null;
  const hasScriptMeta = !!scriptMeta && Object.keys(scriptMeta).length > 0;
  // W353：集失败原因统一走人话解析；同屏「上次失败：…」与下方红条共用同一份解析结果
  const epFailure: EpisodeFailureView | null = episodeFailureView(epDetail?.error);
  const assets = project.assets || [];
  const characters = assets.filter(a => a.kind === 'character');
  const scenes = assets.filter(a => a.kind === 'scene');
  const props = assets.filter(a => a.kind === 'prop');
  const videoActive = !!status?.video_active;
  const imageActive = status ? !!status.image_active : true;
  const budgetOut = isBudgetExhausted(project.spent_cny, project.budget_cny) || project.status === 'blocked';
  const projPct = projectProgressPct(project.episodes_done, project.episodes_target);
  const ratio = shotsReadyRatio(shots);
  const activeTask = project.queue || [];
  const epStatus = String(currentEp?.status || '');
  // W353：failed 集到底败在哪个阶段。优先看本集最近一条 failed 任务（与后端
  // `_episode_failure_stage` 同源）；批量文本失败不带 episode_id，退回错误原文判断剧本。
  const failedStage: DramaStage | null = (() => {
    if (epStatus !== 'failed') return null;
    const own = (tasks || [])
      .filter(t => t.episode_id === epId && t.status === 'failed')
      .sort((a, b) => String(b.created_at || '').localeCompare(String(a.created_at || '')))[0];
    const st = String(own?.stage || '');
    if (STEPS.some(s => s.stage === st)) return st as DramaStage;
    if (/剧本|script|PrecheckBlocked|ValidationError/i.test(String(epDetail?.error || ''))) return 'script';
    return null;
  })();
  const canComposeFull = epStatus === 'video_ready' || epStatus === 'composed' || epStatus === 'exported';
  const epPosition = sortedEpisodes.findIndex(e => e.id === (currentEp?.id || epId));
  const canPrev = epPosition > 0;
  const canNext = epPosition >= 0 && epPosition < sortedEpisodes.length - 1;

  // W316：该阶段已有产物、又提交一次 = 整集重跑（花钱）→ 先问理由。
  // W353：失败集重跑失败阶段同样是重新调用付费模型（后端 submit_stage 一律要求理由），
  // 所以也走同一个授权弹窗，不能无理由裸提交（否则会 422 AUTH_REASON_REQUIRED）。
  // compose 是免费 ffmpeg，不在此列。
  const stageIsPaidRerun = (stage: DramaStage): boolean => {
    if (isProjectStage(stage) || stage === 'compose' || !currentEp) return false;
    if (epStatus === 'failed') return true;
    const i = STEPS.findIndex(s => s.stage === stage);
    return i >= 0 && stageReachedIndex(epStatus, true) > i;
  };
  const runStageWithAuth = (stage: DramaStage, opts?: { force?: boolean }) => {
    if (!stageIsPaidRerun(stage)) { void submitStage(stage, opts); return; }
    const failedRetry = epStatus === 'failed';
    askAuth({
      action: 'manual_rerun_episode',
      title: `重跑本集「${stageLabel(stage)}」？`,
      consequence: failedRetry
        ? `本集上次「${stageLabel(stage)}」失败。重跑会重新调用付费模型并产生费用；成功后集状态会从「失败」恢复。`
        : '该阶段已有产物，重跑会重新调用付费模型并产生费用；已完成的镜可能跳过。',
      confirmText: '重跑',
      run: payload => submitStage(stage, { ...opts, auth: payload }),
    });
  };

  // 各阶段按钮可用性
  const hasOutline = !!outline && Object.keys(outline).length > 0;
  const stageEnabled = (stage: DramaStage): { ok: boolean; why?: string } => {
    // outline 项目级：不看集、不要求有集
    if (isProjectStage(stage)) {
      if (anyRunning) return { ok: false, why: '已有任务在运行' };
      if (budgetOut) return { ok: false, why: '预算已用尽，请先调整预算并解除熔断' };
      return { ok: true };
    }
    if (!currentEp) return { ok: false, why: '请先创建一集' };
    if (anyRunning) return { ok: false, why: '已有任务在运行' };
    if (budgetOut) return { ok: false, why: '预算已用尽，请先调整预算并解除熔断' };
    if (!hasOutline) return { ok: false, why: '请先生成「大纲设定」，才能生成每集产物' };

    const stLabel = episodeStatusMeta(epStatus).label;
    const failed = epStatus === 'failed';
    const stageIdx = STEPS.findIndex(x => x.stage === stage);
    // 失败阶段本身可重跑（W352 后端口径）；其它阶段要求先重跑它
    const isFailedOwnStage = failed && failedStage === stage;
    const failedStageReason = failed && failedStage && failedStage !== stage
      ? `本集是「${stageLabel(failedStage)}」阶段失败，请先重跑「${stageLabel(failedStage)}」`
      : '';
    /** 非剧本阶段重跑时后端要求剧本内容仍在，避免空跑 */
    const needsScriptFirst = (): { ok: boolean; why?: string } | null =>
      hasScriptMeta ? null : { ok: false, why: '本集还没有剧本内容，需先重跑「剧本」' };

    // W353：失败集放行「失败阶段本身」重跑；不能再用笼统的前置提示糊住
    if (stage === 'script') {
      if (canRunStage('script', currentEp, hasOutline, failedStage)) return { ok: true };
      if (failedStageReason) return { ok: false, why: failedStageReason };
      return { ok: false, why: `本集剧本已生成（${stLabel}），无需重跑` };
    }
    if (stage === 'video') {
      if (!videoActive) return { ok: false, why: '未配置视频模型' };
      if (isFailedOwnStage) return needsScriptFirst() || { ok: true };
      if (epStatus === 'voiced') return { ok: true };
      if (epStatus === 'video_ready' || epStatus === 'composed' || epStatus === 'exported') {
        return { ok: false, why: `本集已出片（${stLabel}），重跑视频会重新计费` };
      }
      return {
        ok: false,
        why: failedStageReason || (failed
          ? '需先完成「配音」：本集上次生成失败，请先重新生成本集剧本'
          : '需先完成「配音」'),
      };
    }
    if (stage === 'compose') {
      // 界面只保留完整版：未激活视频模型或本集未推进到视频就绪时不可提交，
      // 否则移动端吸底按钮会在无视频时提交 compose（后端兜底出图文版），形成间接入口
      if (!videoActive) return { ok: false, why: '未配置视频模型' };
      if (isFailedOwnStage) return needsScriptFirst() || { ok: true };
      if (!canComposeFull) return { ok: false, why: '需先完成视频阶段' };
      return { ok: true };
    }
    if ((stage === 'assets' || stage === 'shots') && !imageActive) {
      return { ok: false, why: '请先在设置激活图片模型' };
    }
    if (isFailedOwnStage) return needsScriptFirst() || { ok: true };
    if (canRunStage(stage, currentEp, hasOutline, failedStage)) return { ok: true };

    // 已经越过该阶段：说清「本集推进到哪了」，别再退回笼统的前置提示
    if (stageIdx >= 0 && stageReachedIndex(epStatus, true) > stageIdx) {
      return { ok: false, why: `本集已推进到「${stLabel}」，${stageLabel(stage)}已完成，无需重跑` };
    }
    // 还没到该阶段：说清缺的是哪个前置阶段（失败集指向剧本修复）
    const need = STAGE_REQUIRES_LABEL[stage] || '前置阶段';
    return {
      ok: false,
      why: failedStageReason || (failed
        ? `需先完成「${need}」：本集上次生成失败，请先重新生成本集剧本`
        : `需先完成「${need}」`),
    };
  };

  /* ---------------- 各 Tab 内容 ---------------- */
  // 大纲设定（项目级）：① 故事大纲 ② 人物小传 ③ 场景设计 ④ 道具设计
  // 全局工作区 · 总纲：仅①故事大纲 + 生成入口
  const tabOutline = (
    <OutlineTab
      view="outline"
      dramaId={id} push={push} onContentSaved={() => { void loadAll(); }}
      outline={outline}
      assets={project.assets || []}
      running={outlineRunning}
      enabled={stageEnabled('outline')}
      busy={busyStage === 'outline'}
      onGenerate={force => {
        if (force) {
          setConfirm({
            title: `重新生成大纲与设定？`,
            desc: '会覆盖现有的大纲与人物 / 场景 / 道具中未被你手动编辑（未锁定）的字段；已锁定的字段与各集已生成的分镜、图片、配音都会保留。会调用模型重新生成（计费）。',
            confirmText: '重新生成',
            onConfirm: () => { setConfirm(null); submitStage('outline', { force: true }); },
          });
        } else {
          submitStage('outline');
        }
      }}
      onSaveAsset={async (assetId, patch) => {
        try {
          await api.dramaPatchAsset(assetId, patch);
          push('success', '设定已保存', '被编辑的字段会锁定，重新生成时不覆盖');
          await loadProject();
          return true;
        } catch (e) {
          push('error', '保存失败', errMsg(e));
          return false;
        }
      }}
    />
  );

  // 全局工作区 · 设定：②人物小传 ③场景设计 ④道具设计（文字设定，可编辑与锁定）
  const tabSettings = (
    <OutlineTab
      view="assets"
      dramaId={id} push={push} onContentSaved={() => { void loadAll(); }}
      outline={outline}
      assets={project.assets || []}
      running={outlineRunning}
      enabled={stageEnabled('outline')}
      busy={busyStage === 'outline'}
      onGenerate={force => submitStage('outline', { force })}
      onSaveAsset={async (assetId, patch) => {
        try {
          await api.dramaPatchAsset(assetId, patch);
          push('success', '设定已保存', '被编辑的字段会锁定，重新生成时不覆盖');
          await loadProject();
          return true;
        } catch (e) {
          push('error', '保存失败', errMsg(e));
          return false;
        }
      }}
    />
  );

  const tabScript = (
    <div className="space-y-4">
      {/* 本集内容原位编辑：集纲 + 剧本（不弹模态） */}
      {currentEp && (
        <div className="glass-panel p-4 sm:p-5 space-y-4">
          <DramaInlineContent
            targetType="episode_outline" targetId={currentEp.id}
            label={`第 ${currentEp.idx} 集 · 集纲`}
            push={push} onSaved={() => { void loadAll(); }} />
          <div style={{ borderTop: '1px solid rgb(var(--ink-300))' }} />
          <DramaInlineContent
            targetType="episode_script" targetId={currentEp.id}
            label={`第 ${currentEp.idx} 集 · 剧本`}
            assets={assets as any}
            push={push} onSaved={() => { void loadAll(); }} />
        </div>
      )}
      <div className="glass-panel p-4 sm:p-5 space-y-3">
        <div className="flex items-start justify-between gap-3 flex-wrap">
          <div className="min-w-0">
            <div className="text-[12.5px] font-semibold text-white">本集剧本（⑤ 分集）</div>
            <div className="text-[11px] text-ink-500 mt-0.5">
              {currentEp ? `第 ${currentEp.idx} 集` : '尚未创建集'}
              {epDetail?.duration_actual_sec ? ` · 实际时长 ${epDetail.duration_actual_sec}s` : ''}
              {' · '}镜头 {shots.length} 个（分场数见下方「分场正文」）
            </div>
          </div>
          {(() => {
            const has = epScenes.length > 0 || !!(scriptMeta && Object.keys(scriptMeta).length > 0);
            return (
              <div className="flex flex-col items-end gap-1 shrink-0 max-w-[320px]">
                <StageButton stage="script" label={singleGenAction(has, '本集剧本').label} />
                {/* W353：失败集按钮可点，旁边直接给「上次失败」的可读原因 */}
                {epStatus === 'failed' && epFailure && (
                  <span className="text-[10.5px] text-right truncate max-w-full" data-last-failure
                    style={{ color: 'rgb(var(--status-error-fg))' }} title={epFailure.summary}>
                    上次失败：{epFailure.summary}
                  </span>
                )}
              </div>
            );
          })()}
        </div>
        {!hasOutline && (
          <div className="rounded-lg px-3 py-2.5 text-[11.5px] leading-6 flex items-start gap-2 flex-wrap"
            style={{ background: 'rgba(var(--status-warn-bg),0.08)', border: '1px solid rgba(var(--status-warn-bg),0.3)', color: 'rgb(var(--status-warn-fg))' }}>
            <span className="flex-1 min-w-0">尚未生成大纲与设定：每集剧本依赖项目级的人物 / 场景 / 道具。请先在「大纲」Tab 生成大纲，再回来生成本集剧本。</span>
            <button className="btn-ghost !py-1 !px-2.5 text-[11px] shrink-0" onClick={() => setTab('outline')}>去生成大纲</button>
          </div>
        )}
        {currentEp && (
          <div className="text-[13.5px] text-white" data-episode-title>
            {episodeDisplayTitle(epDetail?.title || currentEp.title, currentEp.idx)}
          </div>
        )}
        {epDetail?.synopsis && <div className="text-[12.5px] text-ink-600 leading-6 whitespace-pre-wrap">{epDetail.synopsis}</div>}
        {epDetail?.prev_summary && (
          <div className="text-[11.5px] text-ink-500 leading-6">
            <span className="text-ink-600">前情摘要：</span>{epDetail.prev_summary}
          </div>
        )}
        {epFailure && <EpisodeFailureNotice view={epFailure} />}
        {epScenes.length === 0 && shots.length === 0 && (
          <div className="py-8 text-center text-[12.5px] text-ink-500">还没有分场与分镜，点击右上「生成本集剧本」</div>
        )}
      </div>

      {shots.length > 0 && (
        <div className="glass-panel !p-0 overflow-hidden">
          <table className="w-full min-w-[680px] text-[12.5px]">
            <thead>
              <tr className="text-left text-ink-500 border-b border-ink-300/70">
                <th className="px-2.5 py-2 font-medium w-10">#</th>
                <th className="px-2.5 py-2 font-medium w-12 hidden sm:table-cell">场号</th>
                <th className="px-2.5 py-2 font-medium">画面描述</th>
                <th className="px-2.5 py-2 font-medium hidden lg:table-cell">镜头语言（只读）</th>
                <th className="px-2.5 py-2 font-medium w-12 hidden sm:table-cell">时长</th>
                <th className="px-2.5 py-2 font-medium w-14 hidden md:table-cell">情绪</th>
                <th className="px-2.5 py-2 font-medium w-14 hidden md:table-cell">运镜</th>
                <th className="px-2.5 py-2 font-medium w-20" title="该镜的台词条数">台词条数</th>
              </tr>
            </thead>
            <tbody>
              {shots.map(s => (
                <tr key={s.id} className="border-b border-ink-300/40" style={{ height: 47 }}>
                  <td className="px-2.5 py-2 text-ink-500 tabular-nums">{s.idx}</td>
                  <td className="px-2.5 py-2 text-ink-500 font-mono hidden sm:table-cell">{s.scene_no || '—'}</td>
                  <td className="px-2.5 py-2 text-ink-700 max-w-[260px]">
                    {(() => {
                      const d = splitSceneDesc(s.scene_desc);
                      return (
                        <>
                          <div className="truncate" title={d.text}>{d.text || '—'}</div>
                          {d.tags.length > 0 && (
                            <div className="flex flex-wrap gap-1 mt-0.5">
                              {d.tags.map((t, i) => (
                                <span key={i} className="chip !py-0 !px-1 text-[9.5px] !h-[16px] !leading-[16px] align-middle"
                                  style={{ background: 'rgb(var(--ink-200))', color: 'rgb(var(--ink-500))' }}>{t}</span>
                              ))}
                            </div>
                          )}
                        </>
                      );
                    })()}
                  </td>
                  <td className="px-2.5 py-2 hidden lg:table-cell"><DramaShotChips shot={s} /></td>
                  <td className="px-2.5 py-2 text-ink-600 tabular-nums hidden sm:table-cell">{s.duration_sec}s</td>
                  <td className="px-2.5 py-2 text-ink-600 hidden md:table-cell">
                    {(() => { const e = emotionLabel(s.emotion); return <span title={e.unknown ? '未识别的枚举值' : undefined}>{e.text}</span>; })()}
                  </td>
                  <td className="px-2.5 py-2 text-ink-600 hidden md:table-cell">
                    {(() => { const c = cameraLabel(s.camera_move); return <span title={c.unknown ? '未识别的枚举值' : undefined}>{c.text}</span>; })()}
                  </td>
                  <td className="px-2.5 py-2 text-ink-600 tabular-nums"
                    title={(s.lines || []).map((l: any) => String(l.text || '')).filter(Boolean).join(' / ') || '该镜没有台词'}>
                    {s.lines?.length || 0} 条
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          <div className="px-3 py-2 text-[10.5px] text-ink-500 border-t border-ink-300/70">
            编辑分镜请到「分镜」Tab（支持行内修改与保存）
          </div>
        </div>
      )}
    </div>
  );

  const modalAsset = assetModalId == null ? null : ((project.assets || []).find((a: DramaAsset) => a.id === assetModalId) || null);
  const tabAssets = (
    <div className="space-y-4">
      <div className="glass-panel p-4 sm:p-5">
        <div className="flex items-start justify-between gap-3 flex-wrap">
          <div className="min-w-0">
            <div className="text-[12.5px] font-semibold text-white">角色 · 场景 · 道具</div>
            <div className="text-[11px] text-ink-500 mt-0.5">
              角色 {characters.length} · 场景 {scenes.length} · 道具 {props.length}
              {' · '}文字设定由「大纲」阶段产出，本阶段只出定妆图
            </div>
          </div>
          {(() => {
            // 批量入口只补没图的（后端 todo = image_path 为空），所以不给「重新生成全部」
            const flags = (assets || []).map((a: any) => a.status === 'imaged' && !!a.image_path);
            const total = flags.length;
            const missing = flags.filter((x: boolean) => !x).length;
            const act = batchGenActions(genStateOf(flags), '定妆图', { missing, total });
            if (!act.fill) {
              return <span className="text-[11px] text-ink-500 shrink-0">{act.statusText}；逐个重出见卡片</span>;
            }
            return <StageButton stage="assets" label={act.fill.label} />;
          })()}
        </div>
        {!imageActive && <WarnLine text="请先在「系统 → 设置」激活图片模型，否则无法生成定妆图。" />}
        <div className="text-[10.5px] text-ink-500 mt-1">
          角色、场景、道具都会生成定妆图（道具为单件特写）；修改文字设定请到「设定」Tab。
        </div>
        {assets.length === 0 && (
          <div className="py-8 text-center text-[12.5px] text-ink-500">
            还没有设定：请先在「大纲」Tab 生成大纲与设定
          </div>
        )}
      </div>

      {/* W344：角色 / 场景 / 道具 —— 网格卡片（缩略图 + 名称），点开弹窗看全部详情 */}
      {characters.length > 0 && (
        <AssetGroup title="角色" count={characters.length}>
          {characters.map(a => (
            <AssetTile key={a.id} asset={a} aspect={project.aspect_ratio} onOpen={() => setAssetModalId(a.id)} />
          ))}
        </AssetGroup>
      )}

      {scenes.length > 0 && (
        <AssetGroup title="场景" count={scenes.length}>
          {scenes.map(a => (
            <AssetTile key={a.id} asset={a} aspect={project.aspect_ratio} onOpen={() => setAssetModalId(a.id)} />
          ))}
        </AssetGroup>
      )}

      {props.length > 0 && (
        <AssetGroup title="道具" count={props.length} note="道具也出定妆图（单件特写）">
          {props.map(a => (
            <AssetTile key={a.id} asset={a} aspect={project.aspect_ratio} onOpen={() => setAssetModalId(a.id)} />
          ))}
        </AssetGroup>
      )}

      {/* 资产详情弹窗：数据与编辑能力一个不少（原平铺卡片的全部内容都在这里） */}
      {modalAsset && (() => {
        const isScene = modalAsset.kind === 'scene';
        const kindLabel = isScene ? '场景图' : '定妆图';
        const hasImg = modalAsset.status === 'imaged' && !!modalAsset.image_path;
        return (
          <div className="fixed inset-0 z-[80] grid place-items-center p-4" role="dialog" aria-modal="true"
            aria-label={`${assetKindLabel(modalAsset.kind)}详情`} data-asset-modal
            style={{ background: 'rgba(0,0,0,0.62)' }} onMouseDown={() => setAssetModalId(null)}>
            <div className="w-full max-w-[720px] max-h-[calc(100vh-24px)] overflow-y-auto p-3 animate-scale-in"
              style={{ background: 'rgb(var(--ink-50))', border: '1px solid rgb(var(--ink-300))', borderRadius: 'var(--radius-lg)' }}
              onMouseDown={e => e.stopPropagation()}>
              <div className="flex items-center gap-2 mb-2 px-1">
                <span className="text-[13px] font-semibold text-white truncate">{assetKindLabel(modalAsset.kind)} · {modalAsset.name}</span>
                <span className="flex-1" />
                <button type="button" className="btn-ghost !py-0.5 !px-2 text-[11px]"
                  onClick={() => setAssetModalId(null)}>关闭</button>
              </div>
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <div className="sm:col-span-2">
                  <AssetCard asset={modalAsset} aspect={project.aspect_ratio} voices={isScene ? [] : voices}
                    onContentSaved={() => { void loadAll(); }}
                    onReload={() => loadProject()}
                    frozen={frozen}
                    askAuth={askAuth}
                    onRegen={() => askAuth({
                      action: 'manual_rerun_image',
                      title: `${hasImg ? '重新生成' : '生成'}「${modalAsset.name}」${kindLabel}？`,
                      consequence: `${singleGenAction(hasImg, kindLabel, { overwrite: false }).confirm} 不影响其他资产。`,
                      confirmText: hasImg ? '重新生成' : '生成',
                      run: async payload => {
                        const r = await api.dramaRegenAssetImage(modalAsset.id, payload);
                        push('info', '已提交重新出图', '稍后刷新查看');
                        setTimeout(() => { loadProject().catch(() => {}); }, 2500);
                        return r;
                      },
                    })}
                    onSaveVoice={async v => {
                      if (isScene) return;
                      try {
                        await api.dramaPatchAsset(modalAsset.id, { voice_id: v || '' });
                        push('success', `已绑定音色：${v || '默认'}`);
                        loadProject();
                      } catch (e) { push('error', '保存音色失败', errMsg(e)); }
                    }}
                    push={push} />
                </div>
              </div>
            </div>
          </div>
        );
      })()}
    </div>
  );

  const qaSummary = qaSummaryApi || qaSummaryOf(shots as any);
  const galleryShots = filterIssueShots(shots, onlyIssues);

  const tabShots = (
    <div className="space-y-4">
      <div className="glass-panel p-4 sm:p-5">
        <div className="flex items-start justify-between gap-3 flex-wrap">
          <div className="min-w-0">
            <div className="text-[12.5px] font-semibold text-white">分镜图</div>
            <div className="text-[11px] text-ink-500 mt-0.5">
              已出图 {ratio.ready} / {ratio.total}（{ratio.pct}%）
              {ratio.failed > 0 && ` · 失败 ${ratio.failed} 镜`}
              {ratio.total > 0 && !ratio.ok && ' · 未达 90% 标准'}
            </div>
          </div>
          <div className="flex items-center gap-2">
            {ratio.failed > 0 && (
              <StageButton stage="shots" label="只补失败镜" compact variant="secondary" />
            )}
            {(() => {
              // 批量入口只补 pending/failed/stale（后端 todo），不给「重新生成全部」
              const flags = shots.map((s: any) => s.image_status === 'ready' || s.image_status === 'stale');
              const total = flags.length;
              const missing = flags.filter((x: boolean) => !x).length;
              const act = batchGenActions(genStateOf(flags), '本集分镜图', { missing, total });
              if (!act.fill) {
                return <span className="text-[11px] text-ink-500 shrink-0">{act.statusText}；逐镜重出见卡片</span>;
              }
              return <StageButton stage="shots" label={act.fill.label} />;
            })()}
          </div>
        </div>
        {/* 本集质检概览：只记录问题，由人决定是否重出（界面不提供自动重跑） */}
        {shots.length > 0 && (
          <div className="mt-2 pt-2 flex items-center gap-2 flex-wrap text-[11px] text-ink-600"
            style={{ borderTop: '1px solid rgb(var(--ink-300))' }}>
            <span>本集 {qaSummary.total} 镜</span>
            <span>· 场景数据问题 L0 {qaSummary.sceneL0} 镜</span>
            <span>· 场景数据告警 L1 {qaSummary.sceneL1} 镜</span>
            <span>· 图像质检告警 {qaSummary.imageQa} 镜</span>
            {qaSummary.unknownShots > 0 && (
              <span className="text-ink-500">· {qaSummary.unknownShots} 镜未返回质检结果（未知）</span>
            )}
            <span className="flex-1" />
            <label className="flex items-center gap-1 cursor-pointer">
              <input type="checkbox" checked={onlyIssues} onChange={e => setOnlyIssues(e.target.checked)} />
              只看有问题的镜
            </label>
          </div>
        )}
        {!imageActive && <WarnLine text="请先在「系统 → 设置」激活图片模型，否则无法生成分镜图。" />}
        {/* W305：空态与「解析不全」都要看到对账结论；镜数>0 时显示红条 / 对齐行 */}
        <ShotParseNotice state={shotParse} />
      </div>

      {shots.length > 0 && (
        <>
          {/* 画廊：卡面只露 2 行中文描述，展开看双语 prompt 三段 */}
          <div className="glass-panel p-3.5">
            <div className="text-[12px] font-semibold text-white mb-2.5">画廊</div>
            <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 xl:grid-cols-5 gap-2.5">
              {galleryShots.map(s => (
                <div key={s.id} className="space-y-1">
                  <ShotImage shot={s} aspect={project.aspect_ratio} onOpen={() => setLightboxShot(s)} />
                  <div className="flex items-center justify-between gap-1">
                    <span className="text-[10.5px] text-ink-500 tabular-nums">#{s.idx}</span>
                    <Chip {...shotStatusMeta(s.image_status)} />
                  </div>
                  {/* blocked 原因（qa_retry_exhausted 等），缺原因不臆测 */}
                  {(() => {
                    const br = parseBlockedReason(s.error);
                    if (!br) return null;
                    return (
                      <div className="text-[10.5px] leading-4 truncate"
                        style={{ color: 'rgb(var(--status-error-fg))' }}
                        title={`${br.label}${br.detail ? `：${br.detail}` : ''}`}>
                        {br.label}
                      </div>
                    );
                  })()}
                  {/* 问题标签：点击展开该镜质检与提示词 */}
                  {(() => {
                    const v = parseShotQa(s);
                    if (!v.issues.length) return null;
                    const kinds = Array.from(new Set(v.issues.map(i => i.kind)));
                    return (
                      <button type="button" className="flex items-center gap-1 flex-wrap text-left"
                        onClick={() => setQaOpenId(prev => prev === s.id ? null : s.id)}>
                        {kinds.map(k => {
                          const meta = issueChipMeta(k);
                          const st = toneChipStyle(meta.tone);
                          return (
                            <span key={k} className="chip !py-0 !px-1.5 text-[10px] !h-[18px] !leading-[18px] align-middle"
                              style={{ background: st.background, color: st.color }}>
                              <span className="badge-dot" style={{ backgroundColor: st.color }} />
                              {meta.label}
                            </span>
                          );
                        })}
                      </button>
                    );
                  })()}
                  {/* 卡面摘要：最多 2 行，不平铺全文 */}
                  <PromptSummary text={resolvePromptView(s).sections.find(x => x.key === 'content')?.text ?? null} />
                  <div className="flex items-center gap-1">
                    <button type="button" className="btn-ghost flex-1 !py-0.5 !px-1.5 text-[10.5px]"
                      disabled={actionDisabled(frozen, 'shot_image')}
                      title={actionDisabled(frozen, 'shot_image') ? FROZEN_TIP : undefined}
                      onClick={() => regen('image', s)}>重生成此镜</button>
                    <button type="button" className="btn-ghost !py-0.5 !px-1.5 text-[10.5px]"
                      aria-expanded={promptOpenId === s.id}
                      onClick={() => setPromptOpenId(prev => prev === s.id ? null : s.id)}>
                      {promptOpenId === s.id ? '收起' : 'Prompt'}
                    </button>
                    <button type="button" className="btn-ghost !py-0.5 !px-1.5 text-[10.5px]"
                      onClick={() => setCandidateShot(s)}>
                      {s.image_status === 'blocked' ? '候选/放行' : '候选'}
                    </button>
                    <button type="button" className="btn-ghost !py-0.5 !px-1.5 text-[10.5px]"
                      aria-expanded={qaOpenId === s.id}
                      onClick={() => setQaOpenId(prev => prev === s.id ? null : s.id)}>
                      {qaOpenId === s.id ? '收起质检' : '质检'}
                    </button>
                  </div>
                </div>
              ))}
            </div>
            {/* 展开的质检面板（问题原因 / 提示词 / 单张重出），行内不弹窗 */}
            {qaOpenId != null && (() => {
              const s = shots.find(x => x.id === qaOpenId);
              return s ? (
                <div className="mt-3 pt-3" style={{ borderTop: '1px solid rgb(var(--ink-300))' }}>
                  <DramaShotQaPanel shot={s as any} push={push}
                    onReload={() => { setQaReloadKey(k => k + 1); if (epDetail) return loadEpisode(epDetail.id); }}
                    onSaved={() => { setQaReloadKey(k => k + 1); if (epDetail) void loadEpisode(epDetail.id); }} />
                </div>
              ) : null;
            })()}
            {/* 展开的 prompt 面板脱离网格，避免挤在窄列里 */}
            {promptOpenId != null && (() => {
              const s = shots.find(x => x.id === promptOpenId);
              return s ? (
                <div className="mt-3 pt-3" style={{ borderTop: '1px solid rgb(var(--ink-300))' }}>
                  <div className="text-[11.5px] font-medium text-white mb-2">第 {s.idx} 镜 · 双语 prompt</div>
                  <DramaPromptPanel shot={s} />
                </div>
              ) : null;
            })()}
          </div>

          {/* HITL 分镜表 */}
          <ShotEditor
            shots={draftShots}
            assets={assets}
            dirty={shotsDirty}
            saving={savingShots}
            onChange={patchShotDraft}
            onSave={saveShots}
            onReset={() => { if (epDetail) loadEpisode(epDetail.id); }}
            onMove={(from, to) => {
              setDraftShots(prev => {
                const next = [...prev];
                const [item] = next.splice(from, 1);
                next.splice(to, 0, item);
                return next;
              });
              setShotsDirty(true);
            }}
            onDelete={i => { setDraftShots(prev => prev.filter((_, k) => k !== i)); setShotsDirty(true); }}
            onInsert={i => {
              setDraftShots(prev => {
                const next = [...prev];
                next.splice(i, 0, emptyShot());
                return next;
              });
              setShotsDirty(true);
            }}
            version={shotsVersion}
          />
        </>
      )}
    </div>
  );

  const tabTts = (
    <div className="space-y-4">
      <div className="glass-panel p-4 sm:p-5">
        <div className="flex items-start justify-between gap-3 flex-wrap">
          <div className="min-w-0">
            <div className="text-[12.5px] font-semibold text-white">配音</div>
            <div className="text-[11px] text-ink-500 mt-0.5">
              已配音 {shots.filter(s => s.audio_status === 'ready' || s.audio_status === 'stale').length} / {shots.length} 镜
              {epDetail?.duration_actual_sec ? ` · 集时长 ${epDetail.duration_actual_sec}s` : ''}
            </div>
          </div>
          {(() => {
            // 批量入口只补 pending/failed/stale（后端 todo）
            const flags = shots.map((s: any) => s.audio_status === 'ready');
            const total = flags.length;
            const missing = flags.filter((x: boolean) => !x).length;
            const act = batchGenActions(genStateOf(flags), '本集配音', { missing, total });
            if (!act.fill) {
              return <span className="text-[11px] text-ink-500 shrink-0">{act.statusText}；逐镜重配见分镜表</span>;
            }
            return <StageButton stage="tts" label={act.fill.label} />;
          })()}
        </div>
        <div className="text-[10.5px] text-ink-500 mt-1">台词按角色绑定音色合成；旁白用项目旁白音色。改动台词后重跑只重配 stale 镜。</div>
      </div>

      {shots.length === 0 ? (
        <ShotParseNotice state={shotParse} />
      ) : (
        <div className="space-y-2" data-parse-scope="tts">
          {/* W305：镜数有但少于声明时，红条要在列表上方（不是只替换空态） */}
          <ShotParseNotice state={shotParse} />
          {shots.map(s => (
            <div key={s.id} className="glass-panel px-3.5 py-2.5 flex items-center gap-3 flex-wrap">
              <span className="text-[11px] text-ink-500 tabular-nums w-8">#{s.idx}</span>
              <Chip {...shotStatusMeta(s.audio_status)} />
              <span className="text-[12px] text-ink-600 min-w-0 flex-1 truncate" title={s.scene_desc}>
                {s.lines?.map(l => l.text).join(' / ') || '（无台词）'}
              </span>
              {(s.audio_status === 'ready' || s.audio_status === 'stale') && (
                <AudioOnce shotId={s.id} revision={`${s.audio_status}:${s.audio_path || ''}`} />
              )}
              <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]" onClick={() => regen('audio', s)}>重配本镜</button>
            </div>
          ))}
        </div>
      )}
    </div>
  );

  const tabVideo = (
    <div className="space-y-4">
      <div className="glass-panel p-4 sm:p-5">
        <div className="flex items-start justify-between gap-3 flex-wrap">
          <div className="min-w-0">
            <div className="text-[12.5px] font-semibold text-white">视频</div>
            <div className="text-[11px] text-ink-500 mt-0.5">
              {videoActive
                ? `视频就绪 ${shots.filter(s => isShotVideoReady(s.video_status)).length} / ${shots.length} 镜`
                : '未配置视频模型：完整版暂不可用，配置后可对已配音的集补跑视频'}
            </div>
          </div>
          {videoActive ? (
            <StageButton stage="video" label="生成本集视频" />
          ) : (
            <span className="chip" style={toneChipStyle('muted')} title="在系统 → 设置激活视频模型后可补跑">
              <span className="badge-dot" style={{ background: 'rgb(var(--status-muted-fg))' }} />
              待配置视频模型
            </span>
          )}
        </div>
        {!videoActive && (
          <div className="mt-2 rounded-lg px-3 py-2 text-[11.5px] leading-6"
            style={{ background: 'rgba(var(--status-info-bg),0.07)', border: '1px solid rgba(var(--status-info-bg),0.3)', color: 'rgb(var(--ink-600))' }}>
            在「系统 → 设置」的模型配置里添加并激活视频模型后，可对本集补跑视频；不会重跑剧本 / 分镜图 / 配音。
          </div>
        )}
      </div>

      {shots.length === 0 ? (
        <ShotParseNotice state={shotParse} />
      ) : (
        <div className="space-y-2" data-parse-scope="video">
          {/* W305：镜数有但少于声明时，红条要在列表上方 */}
          <ShotParseNotice state={shotParse} />
          {shots.map(s => (
            <div key={s.id} className="glass-panel px-3.5 py-2.5 flex items-center gap-3 flex-wrap">
              <span className="text-[11px] text-ink-500 tabular-nums w-8">#{s.idx}</span>
              <Chip {...shotStatusMeta(s.video_status)} />
              {/* 有视频、只是台词未通过：明确标出「有视频」，别和空镜混在一起 */}
              {isShotDialogueFailed(s.video_status) && (
                <span className="text-[10.5px] shrink-0" style={{ color: 'rgb(var(--status-error-fg))' }}>
                  有视频 · 只需重跑此镜
                </span>
              )}
              <span className="text-[12px] text-ink-600 min-w-0 flex-1 truncate" title={s.scene_desc}>{s.scene_desc}</span>
              {videoActive && (
                <>
                  <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]" onClick={() => regen('video', s)}>重试此镜</button>
                  <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]"
                    onClick={() => skipVideo(s)} disabled={s.video_status === 'skipped'}>跳过此镜</button>
                </>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );

  const tabCompose = (
    <div className="space-y-4">
      {/* W305/W308：成片终检横幅（数据源与下载闸门同源；带「重新核验」出路） */}
      {inspError && (
        <div className="text-[11px]" style={{ color: 'rgb(var(--status-warn-fg))' }}>
          终检结果读取失败：{inspError}（按「未齐件」处理，暂不放行）
        </div>
      )}
      <QcBanner view={inspView} inspecting={inspecting} onReinspect={() => void doReinspect()}
        onJumpStage={(st) => { setTab(st); syncHash({ vol: volSeq, ep: currentEp?.idx, stage: st }); }} />

      <div className="glass-panel p-4 sm:p-5">
        <div className="flex items-start justify-between gap-3 flex-wrap">
          <div className="min-w-0">
            <div className="text-[12.5px] font-semibold text-white">合成与导出</div>
            <div className="text-[11px] text-ink-500 mt-0.5">
              完整版 = 分镜视频 + 配音 + 字幕
              {videoActive ? '' : '；需要先配置并激活视频模型'}
            </div>
          </div>
          <div className="flex items-center gap-2 flex-wrap">
            <button type="button"
              className="btn-primary"
              disabled={!videoActive || !canComposeFull || anyRunning || budgetOut}
              title={!videoActive ? '未配置视频模型' : !canComposeFull ? '需先完成视频阶段' : budgetOut ? '预算已用尽' : undefined}
              onClick={() => submitStage('compose')}>
              {epStatus === 'composed' || epStatus === 'exported' ? '重新合成完整版' : '合成完整版'}
            </button>
          </div>
        </div>
        <div className="mt-2 flex items-center gap-2 flex-wrap text-[11px] text-ink-500">
          <span>集状态</span>
          <Chip {...episodeStatusMeta(epStatus)} />
          <span>视频</span>
          <Chip {...videoStatusMeta(epDetail?.video_status)} />
        </div>
      </div>

      {/* 产物预览与下载 */}
      <ComposeOutputs
        ep={epDetail}
        projectTitle={project?.title}
        videoActive={videoActive}
        canFull={canComposeFull}
        push={push}
        frozen={frozen}
        view={inspView}
        onJumpStage={(st) => { setTab(st); syncHash({ vol: volSeq, ep: currentEp?.idx, stage: st }); }} />

      {/* 成本 */}
      <div className="glass-panel p-4 sm:p-5">
        <div className="text-[12.5px] font-semibold text-white mb-2">成本</div>
        <div className="flex items-center gap-3 flex-wrap text-[12px] text-ink-600">
          <span>已花费 <b className="text-white tabular-nums">{fmtMoney(project.spent_cny)}</b></span>
          <span>预算 <b className="text-white tabular-nums">{fmtMoney(project.budget_cny)}</b></span>
          {budgetOut && <Chip label="预算已用尽" tone="warn" />}
        </div>
        <div className="mt-2"><Bar percent={project.budget_cny ? Math.min(100, Number(project.spent_cny) * 100 / Number(project.budget_cny)) : 0} /></div>
        {usage.length > 0 && (
          <div className="mt-3 overflow-x-auto">
            <table className="w-full text-[12px]">
              <thead>
                <tr className="text-left text-ink-500 border-b border-ink-300/70">
                  <th className="py-1.5 pr-3 font-medium">阶段</th>
                  <th className="py-1.5 pr-3 font-medium">调用</th>
                  <th className="py-1.5 pr-3 font-medium">量</th>
                  <th className="py-1.5 font-medium">费用</th>
                </tr>
              </thead>
              <tbody>
                {usage.map((u, i) => (
                  <tr key={`${u.stage}-${i}`} className="border-b border-ink-300/30">
                    <td className="py-1.5 pr-3 text-ink-700">{stageLabel(u.stage)}</td>
                    <td className="py-1.5 pr-3 text-ink-600 tabular-nums">{u.calls}</td>
                    <td className="py-1.5 pr-3 text-ink-600 tabular-nums">{u.chars.toLocaleString()}</td>
                    <td className="py-1.5 text-ink-600 tabular-nums">
                      {fmtMoney(u.cost_cny)}{u.estimated ? <span className="text-ink-500 ml-1 text-[10.5px]">估</span> : null}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  );

  const tabBody: Record<TabKey, ReactNode> = {
    outline: tabOutline, script: tabScript, assets: tabAssets, shots: tabShots,
    tts: tabTts, video: tabVideo, compose: tabCompose,
  };

  // 移动吸底：当前 Tab 的阶段主操作
  const primaryStage: DramaStage = tab === 'compose' ? 'compose' : tab;

  return (
    <div className="space-y-5 pb-20 lg:pb-0">
      {view}

      {/* 顶部 */}
      <div className="animate-fade-in">
        <button className="btn-ghost !py-1 !px-2.5 text-[12px]" onClick={() => goto('#/drama')}>← 返回作品库</button>
        <div className="mt-3 flex items-center gap-2.5 flex-wrap min-w-0">
          <h1 className="headline-lg text-[20px] sm:text-[22px] break-words">{project.title || '(未命名)'}</h1>
          <Chip {...projectStatusMeta(project.status)} />
          <span className="chip-soft chip !py-0.5">{project.genre_major || '—'}{project.genre_minor ? ` · ${project.genre_minor}` : ''}</span>
          <span className="chip-soft chip !py-0.5">{project.aspect_ratio} · {project.duration_target_sec}s/集</span>
        </div>
        <div className="text-[11.5px] text-ink-500 mt-1.5">
          已合成 {project.episodes_done} / {project.episodes_target} 集（{projPct}%）
          {project.source_inspiration_id ? <> · 来源 <a className="underline underline-offset-2" style={{ color: 'rgb(var(--brand-300))' }} href={`#/inspiration/${project.source_inspiration_id}`}>灵感 #{project.source_inspiration_id}</a></> : null}
          {' · '}花费 {fmtMoney(project.spent_cny)} / {fmtMoney(project.budget_cny)}
        </div>
      </div>

      {/* 出图候选挑选 + blocked 人工放行 */}
      {candidateShot && (
        <DramaShotCandidates
          shotId={candidateShot.id}
          shotIdx={candidateShot.idx}
          episodeBlockedShotIds={shots.filter((x: any) => x.image_status === 'blocked').map((x: any) => x.id)}
          onClose={() => setCandidateShot(null)}
          onChanged={() => { if (epDetail) void loadEpisode(epDetail.id); }}
          askAuth={askAuth}
          push={push} />
      )}

      {/* 项目冻结红条：常驻、不折叠（未冻结时不渲染，界面与现在完全一致） */}
      {frozen && (
        <div className="glass-panel px-4 py-3 flex items-center gap-2.5 flex-wrap"
          style={{ background: 'rgba(var(--status-error-bg),0.10)', borderColor: 'rgba(var(--status-error-bg),0.4)' }}
          role="alert">
          <span className="badge-dot shrink-0" style={{ background: 'rgb(var(--status-error-fg))' }} />
          <span className="text-[12.5px]" style={{ color: 'rgb(var(--status-error-fg))' }}>
            {frozenBannerText({ frozen: true, reason: frozenReason, at: frozenAt }, formatDateTime)}
          </span>
          <span className="flex-1" />
          <button type="button" className="btn-ghost !py-1 !px-2.5 text-[11.5px] shrink-0"
            onClick={() => askAuth({
              action: 'project_unfreeze',
              title: '解除项目冻结？',
              consequence: unfreezeConfirmText(frozenReason),
              confirmText: '解冻',
              run: async payload => {
                const r = await api.dramaUnfreeze(id, payload);
                setFrozenOverride(null);
                push('success', '已解冻', '生成入口已恢复');
                await loadProject();
                return r;
              },
            })}>解冻</button>
        </div>
      )}

      {/* 统一内容编辑器（七类内容，契约 §A/§B） */}
      {/* 创建说明：画幅锁定 9:16 / 单集默认 120 秒（来自创建响应，非灵感推断值） */}
      {creation && (
        <div className="glass-panel px-4 py-3 flex items-start gap-2.5 text-[12.5px] flex-wrap"
          style={{ background: 'rgba(var(--status-info-bg),0.06)', borderColor: 'rgba(var(--status-info-bg),0.35)' }}>
          <span className="badge-dot shrink-0 mt-1" style={{ background: 'rgb(var(--status-info-dot))' }} />
          <div className="flex-1 min-w-0 space-y-1">
            {creation.line && (
              <div className="text-ink-700">已按产品规则创建：{creation.line}</div>
            )}
            {creation.notes.map((n, i) => (
              <div key={i} className="text-[11.5px] text-ink-500 leading-5">{n}</div>
            ))}
          </div>
          <button type="button" className="btn-ghost !py-1 !px-2.5 text-[11.5px] shrink-0"
            onClick={() => setCreation(null)}>知道了</button>
        </div>
      )}

      {/* 状态横幅 */}
      {runningTask && (
        <div className="glass-panel px-4 py-3 flex items-center gap-3 flex-wrap"
          style={{ background: 'rgba(var(--status-info-bg),0.06)', borderColor: 'rgba(var(--status-info-bg),0.35)' }}>
          <span className="inline-flex items-center gap-2 text-[13px] text-white shrink-0">
            <span className="w-3.5 h-3.5 border-2 border-brand-400 border-t-transparent rounded-full animate-spin" />
            正在{stageLabel(runningTask.stage)}
            {runningTask.episode_id && episodes.some(e => e.id === runningTask.episode_id)
              ? ` · 第 ${episodes.find(e => e.id === runningTask.episode_id)!.idx} 集` : ''}
            {runningTask.status === 'queued' ? '（排队中）' : ''}
          </span>
          <div className="flex-1 min-w-[120px] max-w-[260px]"><Bar percent={0} indeterminate /></div>
        </div>
      )}

      {budgetOut && (
        <div className="glass-panel px-4 py-3 flex items-center gap-2.5 flex-wrap"
          style={{ background: 'rgba(var(--status-warn-bg),0.07)', borderColor: 'rgba(var(--status-warn-bg),0.4)' }}>
          <span className="badge-dot shrink-0" style={{ background: 'rgb(var(--status-warn-dot))' }} />
          <span className="text-[13px] text-ink-700 flex-1 min-w-0">
            本项目预算已用尽（已花费 {fmtMoney(project.spent_cny)} / {fmtMoney(project.budget_cny)}），已暂停生成。
          </span>
          <button className="btn-ghost !py-1 !px-2.5 text-[11.5px]" onClick={() => goto('#/settings')}>调整预算</button>
          <button className="btn-ghost !py-1 !px-2.5 text-[11.5px]" onClick={unblock}
            disabled={actionDisabled(frozen, 'unblock')}
            title={actionDisabled(frozen, 'unblock') ? FROZEN_TIP : undefined}>解除熔断</button>
        </div>
      )}

      {!videoActive && (
        <div className="glass-panel px-4 py-3 flex items-center gap-2.5 text-[13px]"
          style={{ background: 'rgba(var(--status-muted-bg),0.08)', borderColor: 'rgba(var(--status-muted-bg),0.4)' }}>
          <span className="badge-dot shrink-0" style={{ background: 'rgb(var(--status-muted-fg))' }} />
          <span className="text-ink-600">
            未配置视频模型：视频阶段暂停，完整版需要视频模型、暂不可下载；配置后可对已配音的集补跑视频并合成完整版。
          </span>
        </div>
      )}

      {!imageActive && (
        <div className="glass-panel px-4 py-3 flex items-center gap-2.5 text-[13px]"
          style={{ background: 'rgba(var(--status-warn-bg),0.07)', borderColor: 'rgba(var(--status-warn-bg),0.4)' }}>
          <span className="badge-dot shrink-0" style={{ background: 'rgb(var(--status-warn-dot))' }} />
          <span className="text-ink-700">请先在「系统 → 设置」激活图片模型：角色定妆图与分镜图依赖它。</span>
        </div>
      )}

      {/* 顶层工作区切换 + 步骤条 + 集数触发器（原横向胶囊条已废弃） */}
      <div className="glass-panel p-4 sm:p-5 space-y-4">
        <div className="flex items-center gap-1.5 flex-wrap">
          {WORKSPACES.map(w => (
            <button key={w.key} type="button" onClick={() => {
              setWorkspace(w.key);
              syncHash(w.key === 'global' ? { globalTab: gtab } : { vol: volSeq, ep: currentEp?.idx, stage: tab });
            }}
              className={`px-3 py-1.5 text-[12.5px] font-medium transition-all ${
                workspace === w.key ? 'text-white' : 'text-ink-500 hover:text-ink-800'}`}
              style={{
                borderRadius: 'var(--radius-sm)',
                background: workspace === w.key ? 'rgb(var(--brand-600))' : 'rgb(var(--ink-200))',
                border: `1px solid ${workspace === w.key ? 'rgba(var(--brand-400),0.7)' : 'rgb(var(--ink-300))'}`,
              }}>{w.label}</button>
          ))}
          <span className="flex-1" />
          {workspace === 'episode' && (
            <div className="flex items-center gap-1.5 flex-wrap">
              <button type="button" className="btn-ghost !py-1 !px-2 text-[11.5px]"
                aria-expanded={seasonListOpen} aria-controls="season-ep-list"
                onClick={() => setSeasonListOpen(v => !v)}>
                {seasonListOpen ? '收起集列表' : '本季集列表'}
              </button>
              <button type="button" className="btn-ghost !py-1 !px-2 text-[11.5px]"
                disabled={!canPrev} title="上一集（←）" aria-label="上一集"
                onClick={() => void stepEpisode(-1)}>‹</button>
              <div className="relative">
                <button type="button" className="btn-ghost !py-1 !px-2.5 text-[11.5px] max-w-[320px] truncate"
                  aria-haspopup="listbox" aria-expanded={epMenuOpen}
                  title={currentEp ? episodeDisplayTitle(currentEp.title, currentEp.idx) : '尚未选择集'}
                  onClick={() => setEpMenuOpen(v => !v)}>
                  {currentEp ? `${currentEp.idx}. ${episodeDisplayTitle(currentEp.title, currentEp.idx)}` : '选择集'}
                </button>
                {epMenuOpen && (
                  <>
                    <div className="fixed inset-0 z-40" onClick={() => setEpMenuOpen(false)} />
                    <div className="absolute right-0 mt-1 z-50 w-[320px] max-h-[320px] overflow-y-auto p-1.5"
                      role="listbox" aria-label="选择集"
                      style={{ background: 'rgb(var(--ink-100))', border: '1px solid rgb(var(--ink-300))',
                               borderRadius: 'var(--radius-md)', boxShadow: '0 20px 50px -16px rgba(0,0,0,0.85)' }}>
                      {sortedEpisodes.map(e => {
                        const m = episodeProgressMeta(e as any);
                        const st = toneChipStyle(m.tone);
                        const active = e.id === (currentEp?.id || epId);
                        return (
                          <button key={e.id} type="button" role="option" aria-selected={active}
                            className="w-full text-left px-2 py-1.5 flex items-center gap-2 text-[12px] hover:bg-ink-200"
                            style={{ borderRadius: 'var(--radius-xs)', background: active ? 'rgba(var(--brand-600),0.14)' : undefined }}
                            onClick={() => {
                              setEpMenuOpen(false);
                              if (!active) { void switchEpisode(e.id).then(() => { setVolSeq(undefined); syncHash({ ep: e.idx, stage: tab }); }); }
                            }}>
                            <span className="badge-dot shrink-0" style={{ background: st.color }} />
                            <span className="text-ink-500 tabular-nums w-10 shrink-0">#{e.idx}</span>
                            <span className="text-ink-800 truncate flex-1 min-w-0">{episodeDisplayTitle(e.title, e.idx)}</span>
                            <span className="text-[10.5px] shrink-0" style={{ color: st.color }}>{m.label}</span>
                          </button>
                        );
                      })}
                    </div>
                  </>
                )}
              </div>
              <button type="button" className="btn-ghost !py-1 !px-2 text-[11.5px]"
                disabled={!canNext} title="下一集（→）" aria-label="下一集"
                onClick={() => void stepEpisode(1)}>›</button>
            </div>
          )}
        </div>

        {workspace === 'episode' && (
          <>
            <StepBar episode={epDetail} videoActive={videoActive} hasOutline={hasOutline}
              ctx={{
                assetsCount: (project.assets || []).length,
                imagedCount: (project.assets || []).filter((a: any) => a.status === 'imaged' && !!a.image_path).length,
                shotsCount: shots.length,
                shotsImaged: shots.filter((s: any) => s.image_status === 'ready' || s.image_status === 'stale').length,
                voicedCount: shots.filter((s: any) => s.audio_status === 'ready').length,
              }} />
            <div className="flex items-center gap-2 flex-wrap">
              {currentEp ? (
                <span className="text-[11px] text-ink-500 flex items-center gap-1.5 flex-wrap">
                  {/* 集号与标题分开：集号在前，标题单独一段，不互相冒充 */}
                  <span className="tabular-nums">第 {currentEp.idx} 集</span>
                  <span className="text-ink-700 truncate max-w-[360px]">{episodeDisplayTitle(epDetail?.title || currentEp.title, currentEp.idx)}</span>
                  <Chip {...episodeStatusMeta(epStatus)} />
                  {epDetail && epDetail.status !== 'draft' && epDetail.video_status === 'pending_model' && (
                    <span className="ml-1.5"><Chip {...videoStatusMeta('pending_model')} /></span>
                  )}
                </span>
              ) : (
                <span className="text-[11px] text-ink-500">尚未选择集</span>
              )}
              {episodes.length === 0 ? (
                <button className="btn-ghost !py-1 !px-2.5 text-[11.5px]" onClick={addEpisode}>＋ 创建第 1 集</button>
              ) : episodes.length < (project.episodes_target || 0) ? (
                <button className="btn-ghost !py-1 !px-2.5 text-[11.5px]" onClick={addEpisode}>＋ 加一集</button>
              ) : null}
            </div>
          </>
        )}
      </div>

      {/* W344：本季集列表（左抽屉，可收起；每行：集号 / 标题 / 状态） */}
      {workspace === 'episode' && seasonListOpen && (
        <div className="fixed inset-0 z-[70]" data-season-list>
          <div className="absolute inset-0" style={{ background: 'rgba(0,0,0,0.45)' }} onClick={() => setSeasonListOpen(false)} />
          <aside id="season-ep-list" role="dialog" aria-label="本季集列表"
            className="absolute left-0 top-0 bottom-0 w-[280px] max-w-[85vw] flex flex-col"
            style={{ background: 'rgb(var(--ink-50))', borderRight: '1px solid rgb(var(--ink-300))' }}>
            <div className="px-3.5 py-3 flex items-center gap-2 shrink-0"
              style={{ borderBottom: '1px solid rgb(var(--ink-300))' }}>
              <span className="text-[13px] font-semibold text-white">本季集列表</span>
              <span className="text-[10.5px] text-ink-500">{sortedEpisodes.length} 集</span>
              <span className="flex-1" />
              <button type="button" className="btn-ghost !py-0.5 !px-2 text-[11px]"
                onClick={() => setSeasonListOpen(false)}>收起</button>
            </div>
            <div className="flex-1 overflow-y-auto py-1">
              {sortedEpisodes.map(e => {
                const m = episodeProgressMeta(e as any);
                const st = toneChipStyle(m.tone);
                const active = e.id === (currentEp?.id || epId);
                return (
                  <button key={e.id} type="button"
                    className="w-full text-left px-3 py-2 flex items-center gap-2 hover:bg-ink-200/60"
                    style={{ background: active ? 'rgba(var(--brand-600),0.14)' : undefined,
                             borderBottom: '1px solid rgba(var(--ink-300),0.4)' }}
                    aria-current={active ? 'true' : undefined}
                    onClick={() => {
                      setSeasonListOpen(false);
                      if (!active) { void switchEpisode(e.id).then(() => { setVolSeq(undefined); syncHash({ ep: e.idx, stage: tab }); }); }
                    }}>
                    <span className="badge-dot shrink-0" style={{ background: st.color }} />
                    <span className="text-[11px] text-ink-500 tabular-nums w-10 shrink-0">#{e.idx}</span>
                    <span className="text-[12px] truncate flex-1 min-w-0" style={{ color: active ? 'rgb(var(--color-white))' : 'rgb(var(--ink-800))' }}>
                      {episodeDisplayTitle(e.title, e.idx)}
                    </span>
                    <span className="text-[10px] shrink-0" style={{ color: st.color }}>{m.label}</span>
                  </button>
                );
              })}
              {sortedEpisodes.length === 0 && (
                <div className="px-3 py-6 text-center text-[11.5px] text-ink-500">还没有集</div>
              )}
            </div>
          </aside>
        </div>
      )}

      {/* 阶段 Tab + 内容（桌面左 2/3）+ 右栏 */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-5 items-start">
        <div className="lg:col-span-2 space-y-4 min-w-0">
          <div className="glass-panel !p-1.5 overflow-x-auto">
            <div className="flex items-center gap-1 py-0.5">
              {workspace === 'global'
                ? GLOBAL_TABS.map(t => (
                    <button key={t.key} onClick={() => {
                      if (hasInlineDirty() && !window.confirm('有未保存的内容修改，切换标签会丢弃这些修改。继续？')) return;
                      setGtab(t.key); syncHash({ globalTab: t.key });
                    }}
                      className={`tab-indicator ${gtab === t.key ? 'text-white' : 'text-ink-500 hover:text-ink-800'}`}
                      style={gtab === t.key ? { background: 'rgb(var(--brand-600))' } : undefined}>{t.label}</button>
                  ))
                : EPISODE_TABS.map(t => (
                    <button key={t.key} onClick={() => {
                      if (hasInlineDirty() && !window.confirm('有未保存的内容修改，切换标签会丢弃这些修改。继续？')) return;
                      setTab(t.key as TabKey); syncHash({ vol: volSeq, ep: currentEp?.idx, stage: t.key });
                    }}
                      className={`tab-indicator ${tab === t.key ? 'text-white' : 'text-ink-500 hover:text-ink-800'}`}
                      style={tab === t.key ? { background: 'rgb(var(--brand-600))' } : undefined}>
                      {t.label}
                      {t.key === 'video' && !videoActive && (
                        <span className="ml-1.5 text-[9.5px]" style={{ color: tab === t.key ? 'inherit' : 'rgb(var(--status-muted-fg))' }}>·待配置</span>
                      )}
                    </button>
                  ))}
            </div>
          </div>
          {workspace === 'global' ? (
            gtab === 'outline' ? tabOutline
              : gtab === 'volumes' ? <DramaVolumesPanel dramaId={id} push={push} onContentSaved={() => { void loadAll(); }} />
                : gtab === 'overview' ? <DramaSeasonOverview episodes={project.episodes || []} />
                  : gtab === 'settings' ? tabSettings
                      : tabAssets
          ) : epLoading && !epDetail ? (
            <div className="glass-panel p-5 space-y-3">{[1, 2, 3].map(i => <div key={i} className="skeleton h-8 w-full" />)}</div>
          ) : (
            tabBody[tab]
          )}
        </div>

        {/* 右栏：项目信息 / 任务 */}
        <div className="space-y-4 min-w-0">
          <div className="glass-panel p-4 sm:p-5 space-y-1.5">
            <div className="text-[12.5px] font-semibold text-white mb-1.5">项目信息</div>
            <Kv label="一句话卖点" value={project.logline || '—'} />
            <Kv label="受众" value={project.audience === 'female' ? '女频' : project.audience === 'male' ? '男频' : '—'} />
            <Kv label="题材" value={`${project.genre_major || '—'}${project.genre_minor ? ` · ${project.genre_minor}` : ''}`} />
            <Kv label="视觉风格" value={project.style || '—'} />
            <Kv label="目标集数" value={`${project.episodes_target} 集 × ${project.duration_target_sec}s`} />
            <Kv label="画幅" value={project.aspect_ratio} />
            <Kv label="Prompt 版本" value={project.prompt_version || '—'} />
            <Kv label="创建时间" value={project.created_at ? formatDateTime(project.created_at) : '—'} />
            <Kv label="更新时间" value={project.updated_at ? relativeTime(project.updated_at) : '—'} />

            {/* 旁白音色：speaker=0 的台词使用；修改后 PATCH 项目，下次配音生效 */}
            <div className="pt-2">
              <div className="text-[11px] text-ink-500 mb-1">旁白音色</div>
              {ttsEnabled === false ? (
                // W344：配音阶段关闭时这个字段不产生任何效果，不能留着让人以为能选
                <div className="text-[11.5px] text-ink-500 leading-5" data-tts-disabled>
                  配音：未启用（当前不合成旁白/对白，成片使用视频自带声音）
                </div>
              ) : narratorUnavailable ? (
                <div className="text-[11.5px] text-ink-600 leading-5">
                  {project.narrator_voice_id
                    ? <span className="font-mono">{project.narrator_voice_id}</span>
                    : '使用默认音色'}
                  <span className="text-ink-500"> · 音色列表暂不可用，配音时自动分配</span>
                </div>
              ) : (
                <>
                  <select className="input !py-1.5 text-[12px]" value={project.narrator_voice_id || ''}
                    disabled={narratorSaving}
                    aria-label="旁白音色"
                    onChange={e => saveNarratorVoice(e.target.value)}>
                    <option value="">（使用默认音色）</option>
                    {narratorVoices.map(v => (
                      <option key={v.id} value={v.id}>
                        {v.name}{v.gender ? ` · ${v.gender === 'female' ? '女' : v.gender === 'male' ? '男' : v.gender}` : ''}
                      </option>
                    ))}
                    {/* 已有值不在列表里（音色已下架等）时保留原值，避免静默改掉 */}
                    {project.narrator_voice_id
                      && !narratorVoices.some(v => v.id === project.narrator_voice_id) && (
                      <option value={project.narrator_voice_id}>{project.narrator_voice_id}（当前）</option>
                    )}
                  </select>
                  <div className="text-[10.5px] text-ink-500 mt-1">
                    {narratorSaving ? '保存中…' : '旁白台词使用；修改后下次配音生效'}
                  </div>
                </>
              )}
            </div>
          </div>

          <div className="glass-panel p-4 sm:p-5">
            <div className="flex items-center justify-between gap-2 mb-2">
              <div className="text-[12.5px] font-semibold text-white">任务记录</div>
              <button className="btn-ghost !py-0.5 !px-2 text-[10.5px]" onClick={() => { loadProject(); loadSide(); }}>刷新</button>
            </div>
            {tasks.length === 0 ? (
              <div className="text-[11.5px] text-ink-500 py-2">还没有阶段任务</div>
            ) : (
              <div className="space-y-1.5 max-h-[280px] overflow-y-auto">
                {tasks.slice(0, 12).map(t => {
                  const m = taskStatusMeta(t.status);
                  return (
                    <div key={t.task_id} className="flex items-center gap-2 text-[11.5px]">
                      <Chip {...m} />
                      <span className="text-ink-600">{stageLabel(t.stage)}</span>
                      <span className="text-ink-500 ml-auto tabular-nums">{fmtMoney(t.cost_cny)}</span>
                    </div>
                  );
                })}
              </div>
            )}
            {activeTask.length > 0 && (
              <div className="mt-2 text-[10.5px] text-ink-500">队列中 {activeTask.length} 个任务</div>
            )}
          </div>

          {/* W316：人工操作记录（授权留痕）—— 折叠；接口未就绪时明说，不编数据 */}
          <div className="glass-panel p-4 sm:p-5">
            <div className="flex items-center justify-between gap-2">
              <button type="button" className="flex items-center gap-1.5 text-[12.5px] font-semibold text-white"
                aria-expanded={authListOpen} aria-controls="auth-list-body"
                onClick={() => setAuthListOpen(v => !v)}>
                <span aria-hidden>{authListOpen ? '▾' : '▸'}</span>
                <span>{AUTH_LIST_TITLE}</span>
                {authList.items.length > 0 && (
                  <span className="text-[10.5px] font-normal text-ink-500">（{authList.items.length} 条）</span>
                )}
              </button>
              {authListOpen && (
                <button className="btn-ghost !py-0.5 !px-2 text-[10.5px]"
                  onClick={() => void loadAuthList()}>刷新</button>
              )}
            </div>
            {authListOpen && (
              <div id="auth-list-body" className="mt-2">
                {authList.loading ? (
                  <div className="text-[11.5px] text-ink-500 py-2">读取中…</div>
                ) : authList.notReady ? (
                  <div className="text-[11.5px] py-2 leading-relaxed" style={{ color: 'rgb(var(--status-warn-fg))' }}>
                    {authList.notReady}
                  </div>
                ) : authList.error ? (
                  <div className="text-[11.5px] py-2 leading-relaxed" style={{ color: 'rgb(var(--status-error-fg))' }}>
                    {authList.error}
                  </div>
                ) : authList.items.length === 0 ? (
                  <div className="text-[11.5px] text-ink-500 py-2">{AUTH_LIST_EMPTY}</div>
                ) : (
                  <div className="space-y-1.5 max-h-[240px] overflow-y-auto">
                    {authList.items.map(it => (
                      <div key={it.id} className="text-[11.5px] leading-relaxed">
                        <div className="flex items-center gap-2 flex-wrap">
                          <span className="text-ink-500 tabular-nums">{it.time ? formatDateTime(it.time) : '—'}</span>
                          <span className="text-white">{it.actionLabel}</span>
                          <span className="chip !py-0 !px-1.5 text-[10px]" style={toneChipStyle('muted')}>{it.reasonLabel}</span>
                        </div>
                        <div className="text-ink-600 truncate" title={it.reasonText}>{it.summary || '（无理由文本）'}</div>
                        <div className="text-[10.5px] text-ink-500">{it.actor}</div>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            )}
          </div>

          <div className="glass-panel p-4 sm:p-5">
            <div className="text-[12.5px] font-semibold text-white mb-2">操作</div>
            <button className="btn-ghost w-full mb-2" onClick={() => { loadProject().catch(() => {}); if (epId) loadEpisode(epId).catch(() => {}); loadSide(); }}>
              刷新状态
            </button>
            <div className="text-[10.5px] text-ink-500 leading-relaxed">
              阶段操作作用于当前选中的集；已完成产物会跳过，不重复扣费。
            </div>
          </div>
        </div>
      </div>

      {/* 移动端吸底操作 */}
      <div className="fixed bottom-0 inset-x-0 z-40 lg:hidden"
        style={{ background: 'rgb(var(--ink-50))', borderTop: '1px solid rgb(var(--ink-300))' }}>
        <div className="relative px-4 py-2.5 flex items-center gap-2 max-w-[1280px] mx-auto">
          <button className="btn-ghost shrink-0 !px-2.5" onClick={() => setMobileActionOpen(v => !v)}>阶段</button>
          <div className="flex-1 min-w-0 text-[11.5px] text-ink-600 truncate">
            {currentEp ? `第 ${currentEp.idx} 集 · ${episodeStatusMeta(epStatus).label}` : '尚未创建集'}
          </div>
          <button className="btn-primary shrink-0 !px-3 text-[12px]"
            disabled={!stageEnabled(primaryStage).ok || !!busyStage}
            title={stageEnabled(primaryStage).why}
            onClick={() => runStageWithAuth(primaryStage)}>
            {/* 文案取自 lib/drama 的阶段动作映射：7 个阶段全覆盖，未知阶段兜底为「提交{阶段名}」 */}
            {busyStage === primaryStage ? '提交中…' : stageActionLabel(primaryStage)}
          </button>
          {mobileActionOpen && (
            <div className="absolute right-4 bottom-[calc(100%+6px)] min-w-[160px] p-1.5 z-50 animate-scale-in"
              style={{ background: 'rgb(var(--ink-100))', border: '1px solid rgb(var(--ink-300))', borderRadius: 'var(--radius-md)', boxShadow: '0 20px 50px -16px rgba(0,0,0,0.85)' }}>
              {STEPS.map(s => (
                <button key={s.stage} type="button"
                  className="w-full text-left px-3 py-1.5 text-[12.5px] hover:bg-ink-200"
                  style={{ borderRadius: 'var(--radius-xs)', color: 'rgb(var(--ink-800))' }}
                  onClick={() => {
                    if (hasInlineDirty() && !window.confirm('有未保存的内容修改，切换标签会丢弃这些修改。继续？')) return;
                    setTab(s.stage); setMobileActionOpen(false);
                  }}>{s.tab}</button>
              ))}
            </div>
          )}
        </div>
      </div>

      <ShotLightbox shot={lightboxShot} onClose={() => setLightboxShot(null)} />

      <ConfirmDialog
        open={!!confirm}
        title={confirm?.title || ''}
        desc={confirm?.desc}
        confirmText={confirm?.confirmText || '确认'}
        danger={confirm?.danger}
        onConfirm={() => confirm?.onConfirm()}
        onCancel={() => setConfirm(null)}
      />

      {/* W316：授权理由弹窗（一次操作只问一次；失败保持打开、不丢输入） */}
      {authReq && (
        <DramaAuthorizationDialog
          open
          action={authReq.action}
          title={authReq.title}
          consequence={authReq.consequence}
          target={authReq.target}
          confirmText={authReq.confirmText}
          danger={authReq.danger}
          submitting={authBusy}
          serverError={authError}
          onCancel={closeAuth}
          onSubmit={payload => void submitAuth(payload as { reason_code: string; reason_text: string })}
        />
      )}
    </div>
  );

  /* ---------------- 内部小组件（依赖当前状态） ---------------- */
  function StageButton({ stage, label, compact, variant = 'primary' }: {
    stage: DramaStage; label: string; compact?: boolean; variant?: 'primary' | 'secondary';
  }) {
    const s = stageEnabled(stage);
    // §3.2：同一区域最多一个主按钮。次级操作用紧凑 ghost，避免并排两个 .btn-primary
    const base = variant === 'secondary' ? 'btn-ghost' : 'btn-primary';
    const size = compact || variant === 'secondary' ? '!py-1 !px-2.5 text-[11.5px]' : '';
    const blocked = actionDisabled(frozen, 'stage');
    return (
      <button type="button"
        className={`${base} ${size} shrink-0`}
        disabled={!s.ok || !!busyStage || blocked}
        title={blocked ? FROZEN_TIP : s.why}
        onClick={() => { if (!blocked) runStageWithAuth(stage); }}>
        {busyStage === stage ? '提交中…' : label}
      </button>
    );
  }
}

/* ============================ 分镜编辑表 ============================ */
function toShotInput(s: DramaShot): DramaShotInput {
  return {
    id: s.id, idx: s.idx, scene_desc: s.scene_desc,
    lines: (s.lines || []).map(l => ({ speaker_asset_id: Number(l.speaker_asset_id) || 0, text: String(l.text || ''), emotion: l.emotion })),
    emotion: s.emotion || 'calm', camera_move: s.camera_move || 'static',
    duration_sec: Number(s.duration_sec) || 5,
    asset_ids: Array.isArray(s.asset_ids) ? s.asset_ids : [],
    scene_asset_id: s.scene_asset_id ?? null,
  };
}
function emptyShot(): DramaShotInput {
  return {
    id: null, idx: 0, scene_desc: '', lines: [],
    emotion: 'calm', camera_move: 'static', duration_sec: 5,
    asset_ids: [], scene_asset_id: null,
  };
}

const EMOTIONS = ['calm', 'happy', 'sad', 'angry', 'fearful', 'surprised', 'disgusted', 'tense'];
const CAMERAS = ['static', 'push_in', 'pull_out', 'pan', 'tilt', 'shake'];
const EMOTION_LABEL: Record<string, string> = {
  calm: '平静', happy: '喜悦', sad: '悲伤', angry: '愤怒',
  fearful: '恐惧', surprised: '惊讶', disgusted: '厌恶', tense: '紧张',
};
const CAMERA_LABEL: Record<string, string> = {
  static: '固定', push_in: '推近', pull_out: '拉远', pan: '横移', tilt: '俯仰', shake: '晃动',
};

function ShotEditor({ shots, assets, dirty, saving, onChange, onSave, onReset, onMove, onDelete, onInsert, version }: {
  shots: DramaShotInput[];
  assets: DramaAsset[];
  dirty: boolean;
  saving: boolean;
  onChange: (idx: number, patch: Partial<DramaShotInput>) => void;
  onSave: () => void;
  onReset: () => void;
  onMove: (from: number, to: number) => void;
  onDelete: (idx: number) => void;
  onInsert: (idx: number) => void;
  version: number;
}) {
  const [expanded, setExpanded] = useState<number | null>(null);
  const characters = assets.filter(a => a.kind === 'character');
  const scenes = assets.filter(a => a.kind === 'scene');
  const props = assets.filter(a => a.kind === 'prop');

  return (
    <div className="glass-panel !p-0 overflow-hidden">
      <div className="px-4 py-2.5 flex items-center gap-2 flex-wrap border-b border-ink-300/70">
        <div className="text-[12.5px] font-semibold text-white">分镜表编辑</div>
        <span className="chip-soft chip !py-0.5" title="乐观锁版本号，保存时校验">v{version}</span>
        {dirty && <Chip label="未保存" tone="warn" />}
        <div className="flex-1" />
        <button className="btn-ghost !py-1 !px-2.5 text-[11.5px]" onClick={() => onInsert(shots.length)}>＋ 末尾加镜</button>
        <button className="btn-ghost !py-1 !px-2.5 text-[11.5px]" onClick={onReset} disabled={!dirty || saving}>放弃修改</button>
        <button className="btn-primary !py-1 !px-2.5 text-[11.5px]" onClick={onSave} disabled={!dirty || saving}>
          {saving ? '保存中…' : '保存分镜'}
        </button>
      </div>

      <div className="divide-y divide-ink-300/40">
        {shots.map((s, i) => {
          const open = expanded === i;
          return (
            <div key={`${s.id ?? 'new'}-${i}`} className="px-3.5 py-2.5">
              <div className="flex items-center gap-2 flex-wrap">
                <span className="text-[11px] text-ink-500 tabular-nums w-7">{i + 1}</span>
                <input className="input !py-1 text-[12px] flex-1 min-w-[200px]" value={s.scene_desc}
                  placeholder="画面描述（出图主输入）"
                  onChange={e => onChange(i, { scene_desc: e.target.value })} />
                <select className="input !py-1 !px-2 text-[11px] w-[86px]" value={s.emotion}
                  onChange={e => onChange(i, { emotion: e.target.value })}>
                  {EMOTIONS.map(x => <option key={x} value={x}>{EMOTION_LABEL[x] || x}</option>)}
                </select>
                <select className="input !py-1 !px-2 text-[11px] w-[86px]" value={s.camera_move}
                  onChange={e => onChange(i, { camera_move: e.target.value })}>
                  {CAMERAS.map(x => <option key={x} value={x}>{CAMERA_LABEL[x] || x}</option>)}
                </select>
                <input type="number" className="input !py-1 !px-2 text-[11px] w-[68px]" min={1} max={60} value={s.duration_sec}
                  onChange={e => onChange(i, { duration_sec: Number(e.target.value) || 5 })} title="时长（秒）" />
                <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]"
                  onClick={() => setExpanded(open ? null : i)}>{open ? '收起' : '台词/角色'}</button>
                <div className="flex items-center gap-1">
                  <button type="button" className="btn-ghost !py-0.5 !px-1.5 text-[11px]" title="上移"
                    disabled={i === 0} onClick={() => onMove(i, i - 1)}>↑</button>
                  <button type="button" className="btn-ghost !py-0.5 !px-1.5 text-[11px]" title="下移"
                    disabled={i === shots.length - 1} onClick={() => onMove(i, i + 1)}>↓</button>
                  <button type="button" className="btn-ghost !py-0.5 !px-1.5 text-[11px]" title="上方插入一镜"
                    onClick={() => onInsert(i)}>插</button>
                  <button type="button" className="btn-ghost !py-0.5 !px-1.5 text-[11px]"
                    style={{ color: 'rgb(var(--status-error-fg))' }} title="删除此镜"
                    onClick={() => onDelete(i)}>删</button>
                </div>
              </div>

              {open && (
                <div className="mt-2.5 pl-9 space-y-2.5">
                  {/* 出场角色 / 场景 */}
                  <div className="flex items-center gap-2 flex-wrap">
                    <span className="text-[10.5px] text-ink-500">出场角色</span>
                    {characters.length === 0 && <span className="text-[10.5px] text-ink-500">（尚未生成角色设定）</span>}
                    {characters.map(c => {
                      const on = s.asset_ids.includes(c.id);
                      return (
                        <button key={c.id} type="button"
                          className="px-2 py-0.5 text-[11px] transition-all"
                          style={{
                            borderRadius: 'var(--radius-xs)',
                            background: on ? 'rgba(var(--brand-600),0.9)' : 'rgb(var(--ink-200))',
                            color: on ? 'rgb(var(--color-white))' : 'rgb(var(--ink-700))',
                            border: `1px solid ${on ? 'rgba(var(--brand-400),0.7)' : 'rgb(var(--ink-300))'}`,
                          }}
                          onClick={() => onChange(i, {
                            asset_ids: on ? s.asset_ids.filter(x => x !== c.id) : [...s.asset_ids, c.id],
                          })}>{c.name}</button>
                      );
                    })}
                    <span className="text-[10.5px] text-ink-500 ml-2">主场景</span>
                    <select className="input !py-0.5 !px-2 text-[11px] w-[120px]" value={s.scene_asset_id ?? ''}
                      onChange={e => onChange(i, { scene_asset_id: e.target.value ? Number(e.target.value) : null })}>
                      <option value="">（不指定）</option>
                      {scenes.map(sc => <option key={sc.id} value={sc.id}>{sc.name}</option>)}
                    </select>
                  </div>

                  {/* 台词 */}
                  <div className="space-y-1.5">
                    <div className="flex items-center gap-2">
                      <span className="text-[10.5px] text-ink-500">台词</span>
                      <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]"
                        onClick={() => onChange(i, { lines: [...s.lines, { speaker_asset_id: 0, text: '', emotion: 'calm' }] })}>
                        ＋ 加一句
                      </button>
                    </div>
                    {s.lines.length === 0 && <div className="text-[10.5px] text-ink-500">（无台词，静默镜）</div>}
                    {s.lines.map((l, li) => (
                      <div key={li} className="flex items-center gap-1.5">
                        <select className="input !py-0.5 !px-2 text-[11px] w-[110px]" value={l.speaker_asset_id}
                          onChange={e => {
                            const next = [...s.lines];
                            next[li] = { ...next[li], speaker_asset_id: Number(e.target.value) };
                            onChange(i, { lines: next });
                          }}>
                          <option value={0}>旁白</option>
                          {characters.map(c => <option key={c.id} value={c.id}>{c.name}</option>)}
                        </select>
                        <input className="input !py-0.5 text-[11.5px] flex-1 min-w-[160px]" value={l.text}
                          placeholder="台词文本"
                          onChange={e => {
                            const next = [...s.lines];
                            next[li] = { ...next[li], text: e.target.value };
                            onChange(i, { lines: next });
                          }} />
                        <select className="input !py-0.5 !px-2 text-[11px] w-[80px]" value={l.emotion || 'calm'}
                          onChange={e => {
                            const next = [...s.lines];
                            next[li] = { ...next[li], emotion: e.target.value };
                            onChange(i, { lines: next });
                          }}>
                          {EMOTIONS.map(x => <option key={x} value={x}>{EMOTION_LABEL[x] || x}</option>)}
                        </select>
                        <button type="button" className="btn-ghost !py-0.5 !px-1.5 text-[10.5px]"
                          onClick={() => onChange(i, { lines: s.lines.filter((_, k) => k !== li) })}>×</button>
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </div>
          );
        })}
        {shots.length === 0 && <div className="px-4 py-8 text-center text-[12px] text-ink-500">暂无分镜行</div>}
      </div>
    </div>
  );
}

/* ============================ W305/W308：成片三态横幅 ============================ */
/** 缺件 kind → 深链所在的集内阶段 */
function stageOfMissing(kind: string): EpisodeTabKey | null {
  if (kind === 'shot_parse') return 'shots';
  if (kind === 'script') return 'script';
  if (kind === 'shot_image' || kind === 'shot_video') return kind === 'shot_video' ? 'video' : 'shots';
  if (kind === 'audio_track') return 'tts';
  if (kind === 'subtitle' || kind === 'final_video' || kind === 'qa_report') return 'compose';
  return null;
}

/**
 * 成片三态横幅。
 * ⚠ 完备性（缺件）与质量（阻断）是两层语义：78/84 是「有阻断（画面不合格）」，不是「未齐件」。
 * ⚠ 「历史未检」= 闸门放行但没做过质检，绝不能显示成「通过」。
 */
function QcBanner({ view, onJumpStage, onReinspect, inspecting }: {
  view: InspectionView;
  onJumpStage: (stage: EpisodeTabKey) => void;
  onReinspect: () => void;
  inspecting: boolean;
}) {
  const style = toneChipStyle(view.tone);
  const [open, setOpen] = useState(true);
  const needsFix = view.blockers.length > 0 || view.defects.length > 0;
  // 主列表：阻断优先展示 defective，未齐件展示其余
  const rows = view.status === 'blocked' ? view.defects : view.blockers;
  return (
    <div className="rounded-lg overflow-hidden" data-qc={view.qc} data-inspection-status={view.status}
      data-legacy={view.legacy ? '1' : '0'}
      style={{ background: style.background, border: '1px solid rgba(var(--ink-400),0.45)' }}>
      <div className="px-3.5 py-2.5 flex items-start gap-2.5 flex-wrap">
        <span className="badge-dot shrink-0 mt-1.5" style={{ background: style.color }} />
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2 flex-wrap">
            <span className="text-[12.5px] font-semibold" style={{ color: style.color }}>成片终检：{view.label}</span>
            {view.legacy && <Chip label="历史未检" tone="muted" />}
            {view.checkedAt && (
              <span className="text-[10.5px] text-ink-500 tabular-nums">核验于 {view.checkedAt}</span>
            )}
          </div>
          <div className="text-[11px] text-ink-600 leading-5 mt-0.5">{view.hint}</div>
          {/* 不能下载时说清三件事：缺什么 / 为什么重要 / 怎么办 */}
          {!view.canDownload && (
            <div className="mt-1.5 space-y-1 text-[11px]">
              <div style={{ color: 'rgb(var(--status-error-fg))' }}>
                {view.status === 'blocked'
                  ? `问题是什么：${view.defects.map(b => b.label).join('、') || '质检发现客观缺陷'}`
                  : needsFix
                    ? `缺的是什么：${view.blockers.map(b => b.label).join('、')}`
                    : '缺少终检结果，无法确认成片完整'}
              </div>
              <div className="text-ink-600">
                {view.status === 'blocked'
                  ? '为什么重要：质检发现客观缺陷，放行会把不合格画面当成品交付'
                  : '为什么重要：这些必备件不齐，放行可能把缺件/坏文件当成品交付'}
              </div>
              <div className="text-ink-600">怎么办：按下表逐项补齐；补完点「{REINSPECT_LABEL}」刷新核验结果</div>
            </div>
          )}
          {view.canDownload && view.legacy && (
            <div className="text-[11px] mt-1 text-ink-600">
              按历史口径已放行；这不等于质检通过——该集没有质检报告，画面质量未经核验
            </div>
          )}
        </div>
        <div className="flex items-center gap-2 shrink-0">
          <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]"
            disabled={inspecting}
            title={REINSPECT_HINT}
            onClick={onReinspect}>
            {inspecting ? '核验中…' : REINSPECT_LABEL}
          </button>
          {rows.length > 0 && (
            <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]"
              aria-expanded={open} onClick={() => setOpen(v => !v)}>
              {open ? '收起明细' : `明细（${rows.length}）`}
            </button>
          )}
        </div>
      </div>

      {open && rows.length > 0 && (
        <div className="px-3.5 pb-3 space-y-1.5" data-missing-list="1">
          <div className="text-[11px] text-ink-500">逐项对账（「为什么」「怎么办」已写成人话，真值来源供复核）</div>
          {rows.map((m, i) => {
            const stage = stageOfMissing(m.kind);
            return (
              <div key={`${m.kind}-${i}`} className="px-3 py-2 flex items-start gap-2.5 flex-wrap"
                data-item-kind={m.kind} data-item-state={m.state}
                style={{ background: 'rgb(var(--ink-200))', borderRadius: 'var(--radius-sm)', border: '1px solid rgb(var(--ink-300))' }}>
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2 flex-wrap">
                    <span className="text-[12px] font-medium text-ink-800">{m.label}</span>
                    <span className="chip-soft chip !py-0.5 text-[10.5px]">
                      {INSPECTION_STATE_LABEL[m.state] || m.state}
                    </span>
                  </div>
                  {m.message && <div className="text-[11px] text-ink-600 mt-1 break-words">{m.message}</div>}
                  <div className="text-[11px] text-ink-600 mt-0.5 break-words">为什么：{m.why}</div>
                  <div className="text-[11px] text-ink-600 mt-0.5 break-words">怎么办：{m.next}</div>
                  {m.sourceOfTruth && (
                    <div className="text-[10.5px] text-ink-500 mt-0.5 break-words">真值来源：{m.sourceOfTruth}</div>
                  )}
                </div>
                {stage && (
                  <button type="button" className="btn-ghost !py-1 !px-2 text-[11px] shrink-0"
                    onClick={() => onJumpStage(stage)}>去「{stageLabel(stage)}」处理</button>
                )}
              </div>
            );
          })}
          <div className="text-[10.5px] text-ink-500">{REINSPECT_HINT}；若补齐后仍不放行，{NO_REINSPECT_API_TEXT}</div>
        </div>
      )}
    </div>
  );
}

/**
 * 分镜表对账红条。
 * 关键：`parsed_zero`（剧本有了但解析出 0 条）绝不能和 `not_generated`（还没生成）长得一样。
 */
function ShotParseNotice({ state }: { state: ShotParseState }) {
  if (state.kind === 'ok') {
    if (state.expected == null) return null;
    return (
      <div className="text-[11px] text-ink-500" data-parse="ok">
        分镜表对账：应有 {state.expected} 镜 / 解析到 {state.actual} 镜 · 一致
      </div>
    );
  }
  if (state.kind === 'not_generated') {
    return (
      <div className="glass-panel py-10 text-center text-[12.5px] text-ink-500" data-parse="not-generated">
        还没有分镜，请先生成剧本
      </div>
    );
  }
  const text = state.kind === 'parsed_zero'
    ? parsedZeroText({ expected: state.expected, scenes: state.scenes })
    : shotMismatchText(state.expected, state.actual);
  return (
    <div className="rounded-lg px-3.5 py-2.5 flex items-start gap-2.5" data-parse={state.kind}
      style={{ background: 'rgba(var(--status-error-bg),0.10)', border: '1px solid rgba(var(--status-error-bg),0.4)' }}
      role="alert">
      <span className="badge-dot shrink-0 mt-1.5" style={{ background: 'rgb(var(--status-error-fg))' }} />
      <div className="min-w-0 text-[12px]" style={{ color: 'rgb(var(--status-error-fg))' }}>
        <div className="font-medium">{text}</div>
        {state.kind === 'parsed_zero' && (
          <div className="text-[11px] mt-0.5" style={{ color: 'rgb(var(--ink-600))' }}>
            这不是「还没生成」：剧本在场、分镜行没落库，属数据事故。重新解析分镜可修复，别重跑整集。
          </div>
        )}
      </div>
    </div>
  );
}

/* ============================ 成片产物 ============================ */
function ComposeOutputs({ ep, projectTitle, videoActive, canFull, push, frozen = false, view, onJumpStage }: {
  ep: DramaEpisode | null;
  projectTitle?: string;
  videoActive: boolean;
  canFull: boolean;
  push: (t: Toast['type'], title: string, desc?: string) => void;
  /** 项目冻结：导出入口禁用 */
  frozen?: boolean;
  /** W308：终检视图（与下载闸门同源）；canDownload 为 false 时禁用 */
  view: InspectionView;
  onJumpStage: (stage: EpisodeTabKey) => void;
}) {
  const [fullUrl, setFullUrl] = useState<string | null>(null);
  const [err, setErr] = useState('');
  const fullRef = useRef<string | null>(null);

  useEffect(() => () => {
    if (fullRef.current) URL.revokeObjectURL(fullRef.current);
  }, []);

  // 集或状态变化后清空旧预览
  useEffect(() => { setFullUrl(null); setErr(''); }, [ep?.id, ep?.status, ep?.video_status]);

  const loadPreview = async () => {
    if (!ep) return;
    setErr('');
    try {
      const u = await api.dramaPreviewUrl(ep.id, 'full');
      if (fullRef.current) URL.revokeObjectURL(fullRef.current);
      fullRef.current = u;
      setFullUrl(u);
    } catch (e) {
      setErr(errMsg(e));
    }
  };

  const [dlBusy, setDlBusy] = useState(false);

  /**
   * 成片下载：先换短时效票据，再用 <a href> 走浏览器原生下载（有进度、可续传）。
   * 旧方案是整文件 fetch 成 Blob 后才触发保存，24MB 要等全部传完才出现下载任务。
   * ticket 接口未上线（404/501）时回退旧方案，保证功能不中断。
   * 界面只保留完整版，storyboard（图文版）不再有入口。
   */
  const download = async () => {
    if (!ep || dlBusy) return;
    // 回退方案（Blob）没有响应头可依，用与后端一致的规范名兜底：
    // 项目名_第NN集_完整版.mp4（后端会在 Content-Disposition 里带日期版本）
    const safeTitle = (projectTitle || '漫剧')
      .replace(/[\\/:*?"<>|\r\n\t]/g, '')
      .trim()
      .slice(0, 40) || '漫剧';
    const name = `${safeTitle}_第${String(ep.idx).padStart(2, '0')}集_完整版.mp4`;
    setDlBusy(true);
    setErr('');
    try {
      let url: string;
      try {
        url = await api.dramaDownloadTicket(ep.id, 'full');
      } catch (e) {
        const st = Number((e as any)?.status) || 0;
        if (st === 404 || st === 501) {
          // ticket 接口未上线：回退整文件 Blob 方案（无进度，但不中断功能）
          await api.dramaDownload(ep.id, 'full', name);
          push('success', '已开始下载');
          return;
        }
        throw e;
      }
      const a = document.createElement('a');
      a.href = url;
      // 不设 download：让后端/对象存储的 Content-Disposition 决定文件名，
      // 否则同源下载时这里会盖掉更规范的官方命名。
      a.rel = 'noopener';
      document.body.appendChild(a);
      a.click();
      a.remove();
      push('success', '已开始下载', '可在浏览器下载栏查看进度');
    } catch (e) {
      const msg = errMsg(e);
      setErr(msg);
      push('error', '下载失败', msg);
    } finally {
      setDlBusy(false);
    }
  };

  if (!ep) return null;

  // 完整版可用 = 已激活视频模型且本集已推进到视频就绪及以后
  const available = videoActive && canFull;
  // W308：终检闸门（与后端 _raise_if_qa_blocked 同源：只有 pass 放行，legacy 也是 pass）
  const qcBlocked = !view.canDownload;
  // 两层分开说：阻断说阻断，缺件说缺件（不许把「有阻断」写成「成片缺件」）
  const qcBlockReason = view.status === 'blocked'
    ? `质检有阻断（${view.defects.map(b => b.label).join('、') || '客观缺陷'}），请先修复后再下载`
    : (view.blockers.length
      ? `成片缺件（${view.blockers.map(b => b.label).join('、')}），未通过完备性检查，禁止下载`
      : '没有拿到终检结果，无法确认成片完整，禁止下载');

  return (
    <div className="glass-panel p-4 sm:p-5 space-y-3">
      <div className="text-[12.5px] font-semibold text-white">成片</div>
      {err && <ErrorLine text={err} />}

      <div className="surface p-3 space-y-2" style={{ borderRadius: 'var(--radius-sm)' }}>
        <div className="flex items-center gap-2 flex-wrap">
          <span className="text-[12px] font-medium text-white">完整版</span>
          <Chip label="视频 + 配音 + 字幕" tone="cold" />
          {!videoActive && <Chip label="待配置视频模型" tone="muted" />}
        </div>
        {available ? (
          <>
            {fullUrl
              ? <video src={fullUrl} controls className="w-full max-h-[320px] bg-black" style={{ borderRadius: 'var(--radius-xs)' }} />
              : <button type="button" className="btn-ghost w-full !py-1.5 text-[11.5px]"
                  disabled={qcBlocked}
                  title={qcBlocked ? qcBlockReason : undefined}
                  onClick={loadPreview}>加载预览</button>}
            <button type="button" className="btn-primary w-full !py-1.5 text-[11.5px]"
              disabled={dlBusy || actionDisabled(frozen, 'download') || qcBlocked}
              title={actionDisabled(frozen, 'download') ? FROZEN_TIP : qcBlocked ? qcBlockReason : undefined}
              onClick={download}>
              {dlBusy ? '准备下载…' : '下载完整版 MP4'}
            </button>
            {/* W308：禁用原因就地说清（缺什么 / 为什么重要 / 怎么办），不只弹 toast */}
            {qcBlocked && (
              <div className="rounded-lg px-3 py-2 space-y-1" data-download-blocked={view.qc}
                style={{ background: 'rgba(var(--status-error-bg),0.10)', border: '1px solid rgba(var(--status-error-bg),0.35)' }}>
                <div className="text-[11.5px]" style={{ color: 'rgb(var(--status-error-fg))' }}>
                  未放行下载：{qcBlockReason}
                </div>
                <div className="text-[10.5px] text-ink-600 break-words">
                  为什么重要：{view.status === 'blocked'
                    ? '放行会把质检不合格的画面当成品交付'
                    : '放行可能把缺件或坏文件当成品交付'}
                </div>
                <div className="text-[10.5px] text-ink-600 break-words">
                  怎么办：逐项补齐后点上方「{REINSPECT_LABEL}」刷新核验；仍不放行则{NO_REINSPECT_API_TEXT}
                </div>
                <div className="flex items-center gap-2 flex-wrap">
                  {(view.defects.length > 0 || view.blockers.length > 0) && (() => {
                    const first = (view.defects[0] || view.blockers[0]);
                    const stage = stageOfMissing(first.kind) || 'compose';
                    return (
                      <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]"
                        onClick={() => onJumpStage(stage)}>
                        去「{stageLabel(stage)}」处理
                      </button>
                    );
                  })()}
                  {view.status === 'blocked' && (
                    <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]" onClick={() => onJumpStage('shots')}>
                      去看质检结论
                    </button>
                  )}
                </div>
              </div>
            )}
          </>
        ) : (
          /* 视频未配置 / 未生成：明确说明，不静默隐藏 */
          <div className="py-4 px-2 text-center space-y-1">
            <div className="text-[12px] text-ink-700">完整版需要视频模型，暂不可下载</div>
            <div className="text-[11px] text-ink-500">
              {videoActive
                ? '本集尚未完成视频阶段：先在「视频」Tab 生成本集视频，再回来合成完整版。'
                : '在「系统 → 设置」激活视频模型后，可对已配音的集补跑视频并合成完整版。'}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

/* ============================ 资产卡片 ============================ */
function AssetCard({ asset, aspect, voices, onRegen, askAuth, onSaveVoice, push, noImage, onContentSaved, onReload, frozen = false }: {
  asset: DramaAsset;
  aspect: string;
  voices: Voice[];
  onRegen: () => void;
  /** W316：单张出图是付费动作 → 交给页面级授权弹窗（一次只问一次） */
  askAuth?: (req: AuthRequest) => void;
  onSaveVoice: (voiceId: string) => Promise<void>;
  push: (t: Toast['type'], title: string, desc?: string) => void;
  /** 道具：不出定妆图，只显示文字设定 */
  noImage?: boolean;
  onContentSaved?: (resp: any) => void;
  /** 轮询用：重新拉项目数据 */
  onReload?: () => Promise<any> | void;
  /** 项目冻结：禁用所有出图入口 */
  frozen?: boolean;
}) {
  const [voice, setVoice] = useState(asset.voice_id || '');
  // 单个目标手动出图：确认 → 提交 → 轮询 → 原地换图
  const [imgConfirm, setImgConfirm] = useState(false);
  const [imgBusy, setImgBusy] = useState(false);
  const [imgError, setImgError] = useState('');
  const [modelLabel, setModelLabel] = useState('');
  const startStatusRef = useRef<string>('');
  // state 级重出图：按 state_id 记录确认 / 进行中 / 错误 / 起始指纹
  const stateRows = assetStateRows(asset as any);
  const showStates = shouldShowStateRows(stateRows);
  const [stateConfirmId, setStateConfirmId] = useState<number | null>(null);
  const [stateBusyId, setStateBusyId] = useState<number | null>(null);
  const [stateError, setStateError] = useState<{ id: number; text: string } | null>(null);
  const stateStartRef = useRef<Record<number, string>>({});
  const [ttsBusy, setTtsBusy] = useState(false);
  const [audioUrl, setAudioUrl] = useState<string | null>(null);
  const audioRef = useRef<string | null>(null);

  useEffect(() => () => { if (audioRef.current) URL.revokeObjectURL(audioRef.current); }, []);

  // 后端资产视图没有 image_status：用 status==='imaged' + image_path 判断有无图
  const hasImage = asset.status === 'imaged' && !!asset.image_path;

  const submitStateRegen = async (st: { id: number; label: string; version: number; hasImage: boolean; status: string }) => {
    setStateBusyId(st.id); setStateError(null);
    stateStartRef.current[st.id] = `${st.version}:${st.hasImage}:${st.status}`;
    try {
      const resp: any = await api.dramaRegenAssetStateImage(Number(asset.id), st.id);
      const r = parseStateRegen(resp);
      setStateConfirmId(null);
      push('info', r.status === 'running' ? '这一套已在生成中' : `已提交「${st.label}」出图`,
        r.deduplicated ? '重复点击不重复扣费' : '生成中，完成后自动换图');
    } catch (e: any) {
      setStateError({ id: st.id, text: stateRegenErrorText((e as any)?.body, String((e as any)?.message || '提交失败')) });
      setStateBusyId(null);
    }
  };

  // 只轮询这一套：版本 / 有无图 / 状态变化即结束
  useEffect(() => {
    if (stateBusyId == null) return;
    const st = stateRows.find(r => r.id === stateBusyId);
    if (!st) { setStateBusyId(null); return; }
    const now = `${st.version}:${st.hasImage}:${st.status}`;
    if (now !== stateStartRef.current[stateBusyId]) {
      setStateBusyId(null);
      if (st.hasImage) push('success', `「${st.label}」已出图`);
      else if (st.status === 'failed') setStateError({ id: st.id, text: '出图失败，原图保持不变' });
      return;
    }
    const t = setTimeout(() => { void onReload?.(); }, 4000);
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [stateBusyId, stateRows.map(r => `${r.id}:${r.version}:${r.hasImage}:${r.status}`).join('|')]);

  const openImgConfirm = async () => {
    setImgError('');
    setImgConfirm(true);
    if (!modelLabel) {
      try {
        const cfg: any = await api.providersGet();
        const act = cfg?.active?.image || {};
        const prov = (cfg?.providers || []).find((p: any) => p.id === act.provider_id);
        const mdl = (prov?.models || []).find((m: any) => m.id === act.model_id);
        setModelLabel(mdl?.label || act.model_id || prov?.label || '未配置图片模型');
      } catch { setModelLabel('未配置图片模型'); }
    }
  };

  const submitRegen = () => {
    const img = asset.status === 'imaged' && !!asset.image_path;
    const run = async (payload: Record<string, string>) => {
      setImgBusy(true); setImgError('');
      startStatusRef.current = `${asset.status}:${asset.image_seed ?? ''}:${asset.image_path ?? ''}`;
      try {
        const r = await api.dramaRegenAssetImage(asset.id, payload);
        push('info', '已提交出图', '生成中，完成后自动换图');
        return r;
      } catch (e: any) {
        setImgError(String(e?.detail || e?.message || '提交失败'));
        setImgBusy(false);
        throw e;
      }
    };
    setImgConfirm(false);
    if (!askAuth) { void run({}); return; }
    askAuth({
      action: 'manual_rerun_image',
      title: img ? '重新生成这张定妆图？' : '生成这张定妆图？',
      consequence: `${singleGenAction(img, '定妆图', { overwrite: false }).confirm}`
        + ` 当前模型：${modelLabel || '读取中…'}；预估积分：按实际扣费。`,
      confirmText: '确认生成',
      run,
    });
  };

  // 轮询：父组件刷新后状态变化即结束
  useEffect(() => {
    if (!imgBusy) return;
    const now = `${asset.status}:${asset.image_seed ?? ''}:${asset.image_path ?? ''}`;
    if (now !== startStatusRef.current) {
      setImgBusy(false);
      if (asset.status === 'imaged' && asset.image_path) push('success', '定妆图已生成');
      else if (asset.status === 'failed') setImgError('出图失败，请查看任务记录');
      return;
    }
    const t = setTimeout(() => { void onReload?.(); }, 4000);
    return () => clearTimeout(t);
  }, [imgBusy, asset.status, asset.image_seed, asset.image_path, onReload, push]);

  const preview = async () => {
    if (!voice) { push('error', '请先绑定音色'); return; }
    setTtsBusy(true);
    try {
      const r = await api.preview('我是' + (asset.name || '角色') + '，今日便要他们记住我的名字。', voice);
      const u = await fetchAudioAsBlobUrl(r.audio_url);
      if (audioRef.current) URL.revokeObjectURL(audioRef.current);
      audioRef.current = u;
      setAudioUrl(u);
    } catch (e) {
      push('error', '试听失败', errMsg(e));
    } finally { setTtsBusy(false); }
  };

  return (
    <div className="glass-panel p-3.5 space-y-2.5">
      {noImage ? (
        <div className="w-full grid place-items-center surface py-6"
          style={{ borderRadius: 'var(--radius-sm)' }}>
          <span className="text-[11px] text-ink-500">此资产不出图</span>
        </div>
      ) : (
        <AssetImage asset={asset} aspect={aspect} />
      )}
      {/* 单个目标手动出图：二次确认写明计费 */}
      <div className="space-y-1.5">
        <div className="flex items-center gap-2 flex-wrap">
          <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]"
            disabled={imgBusy || actionDisabled(frozen, 'asset_image')}
            title={actionDisabled(frozen, 'asset_image') ? FROZEN_TIP : undefined}
            onClick={() => void openImgConfirm()}>
            {imgBusy ? '生成中…' : assetLevelButtonLabel(hasImage)}
          </button>
          {imgError && (
            <span className="text-[10.5px]" style={{ color: 'rgb(var(--status-error-fg))' }}>{imgError}</span>
          )}
        </div>
        {imgConfirm && (
          <div className="surface !p-2.5 space-y-1.5" style={{ borderRadius: 'var(--radius-sm)' }}>
            <div className="text-[11.5px] text-white">
              {hasImage ? '重新生成这张定妆图？' : '生成这张定妆图？'}
            </div>
            <div className="text-[10.5px] text-ink-600">
              {singleGenAction(hasImage, '定妆图', { overwrite: false }).confirm}
              {' '}当前模型：{modelLabel || '读取中…'}；预估积分：按实际扣费。
            </div>
            <div className="flex items-center gap-2 justify-end">
              <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]"
                onClick={() => setImgConfirm(false)}>取消</button>
              <button type="button" className="btn-primary !py-0.5 !px-2.5 text-[10.5px]"
                disabled={imgBusy} onClick={() => void submitRegen()}>确认生成</button>
            </div>
          </div>
        )}
      </div>

      {/* 多状态：每套一行（单状态不套多余层级） */}
      {showStates && (
        <div className="space-y-1.5 pt-1" style={{ borderTop: '1px solid rgb(var(--ink-300))' }}>
          <div className="text-[10.5px] text-ink-500">按状态分别出图（每套独立版本）</div>
          {stateRows.map(st => {
            const m = stateRowModel(st.hasImage, stateBusyId === st.id);
            return (
              <div key={st.id} className="surface !p-2 space-y-1" style={{ borderRadius: 'var(--radius-sm)' }}>
                <div className="flex items-center gap-1.5 flex-wrap text-[11px]">
                  <span className="text-white">{st.label}</span>
                  <span className="text-ink-500 tabular-nums">v{st.version}</span>
                  <span className="chip !py-0 !px-1.5 text-[10px] !h-[16px] !leading-[16px] align-middle"
                    style={{ background: 'rgb(var(--ink-200))', color: st.hasImage ? 'rgb(var(--status-success-fg))' : 'rgb(var(--ink-500))' }}>
                    {st.hasImage ? '有图' : '无图'}
                  </span>
                  {st.isDefault && <span className="text-[10px] text-ink-500">默认</span>}
                  <span className="flex-1" />
                  {/* 缩略图：只有默认状态能复用资产图接口，其它状态接口未提供按状态取图 */}
                  <span className="text-[10px] text-ink-500">
                    {st.isDefault ? '' : '（接口未提供按状态取图）'}
                  </span>
                  <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]"
                    disabled={m.disabled || actionDisabled(frozen, 'asset_state_image')}
                    title={actionDisabled(frozen, 'asset_state_image') ? FROZEN_TIP : undefined}
                    onClick={() => { setStateError(null); setStateConfirmId(st.id); }}>
                    {m.label}
                  </button>
                </div>
                {stateConfirmId === st.id && (
                  <div className="surface !p-2 space-y-1.5" style={{ borderRadius: 'var(--radius-sm)' }}>
                    <div className="text-[11px] text-white">确认重出「{st.label}」？</div>
                    <div className="text-[10.5px] text-ink-600">{stateConfirmText(st.label)}</div>
                    <div className="flex items-center gap-2 justify-end">
                      <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]"
                        onClick={() => setStateConfirmId(null)}>取消</button>
                      <button type="button" className="btn-primary !py-0.5 !px-2.5 text-[10.5px]"
                        onClick={() => void submitStateRegen(st)}>确认重出</button>
                    </div>
                  </div>
                )}
                {stateError?.id === st.id && (
                  <div className="text-[10.5px]" style={{ color: 'rgb(var(--status-error-fg))' }}>{stateError.text}</div>
                )}
              </div>
            );
          })}
        </div>
      )}

      {/* 资产原位编辑：与「设定」Tab 共用同一套块 */}
      <div className="pt-1" style={{ borderTop: '1px solid rgb(var(--ink-300))' }}>
        <DramaAssetInlineBlocks asset={asset} push={push} onSaved={onContentSaved} />
      </div>

      <div className="flex items-center gap-2 min-w-0">
        <span className="text-[13px] font-medium text-white truncate">{asset.name}</span>
        <Chip label={assetKindLabel(asset.kind)} tone={asset.kind === 'character' ? 'cold' : asset.kind === 'scene' ? 'ok' : 'muted'} />
        {asset.role_type && (
          <span className="chip-soft chip !py-0.5">{roleTypeLabel(asset.kind, asset.role_type)}</span>
        )}
        {asset.gender && <span className="text-[10.5px] text-ink-500">{asset.gender === 'female' ? '女' : asset.gender === 'male' ? '男' : ''}</span>}
      </div>


      {asset.kind === 'character' && (
        <div className="space-y-1.5">
          <div className="flex items-center gap-1.5">
            <select className="input !py-1 !px-2 text-[11px] flex-1 min-w-0" value={voice}
              onChange={e => { setVoice(e.target.value); onSaveVoice(e.target.value); }}>
              <option value="">（默认音色）</option>
              {voices.map(v => <option key={v.id} value={v.id}>{v.name}{v.gender ? ` · ${v.gender}` : ''}</option>)}
            </select>
            <button className="btn-ghost !py-1 !px-2 text-[11px] shrink-0" onClick={preview} disabled={ttsBusy || !voice}>
              {ttsBusy ? '合成中…' : '试听'}
            </button>
          </div>
          {audioUrl && <audio src={audioUrl} controls className="w-full h-8" />}
        </div>
      )}

      {!noImage && (
        <button className="btn-ghost w-full !py-1 text-[11.5px]" onClick={onRegen}>
          {singleGenAction(hasImage, '定妆图', { overwrite: false }).label}
        </button>
      )}
    </div>
  );
}

/** TTS 试听返回的是带 token 的直链或相对路径：统一转 Blob URL 以便 <audio> 播放 */
async function fetchAudioAsBlobUrl(url: string): Promise<string> {
  if (url.startsWith('blob:')) return url;
  const token = getToken();
  const r = await fetch(url, { headers: token ? { Authorization: `Bearer ${token}` } : undefined });
  if (!r.ok) throw new Error(`音频获取失败 HTTP ${r.status}`);
  return URL.createObjectURL(await r.blob());
}

/* ============================ 小构件 ============================ */
function Kv({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex gap-2 text-[11.5px] leading-6">
      <span className="text-ink-500 shrink-0 w-[72px]">{label}</span>
      <span className="text-ink-700 min-w-0 break-words">{value}</span>
    </div>
  );
}

function WarnLine({ text }: { text: string }) {
  return (
    <div className="mt-2 rounded-lg px-3 py-2 text-[11.5px]"
      style={{ background: 'rgba(var(--status-warn-bg),0.08)', border: '1px solid rgba(var(--status-warn-bg),0.3)', color: 'rgb(var(--status-warn-fg))' }}>
      {text}
    </div>
  );
}

/**
 * W353：集失败原因。第一行是能看懂的人话，机器原文收进「查看技术细节」（默认收起）。
 * 用户不需要知道 PrecheckBlocked 是什么；需要核对细节时再展开原文。
 */
function EpisodeFailureNotice({ view }: { view: EpisodeFailureView }) {
  return (
    <div className="rounded-lg px-3 py-2 text-[11.5px] break-words" data-failure-notice
      style={{ background: 'rgba(var(--status-error-bg),0.08)', border: '1px solid rgba(var(--status-error-bg),0.3)', color: 'rgb(var(--status-error-fg))' }}>
      <div className="font-medium leading-6">{view.summary}</div>
      <details className="mt-1" data-failure-details>
        <summary className="cursor-pointer select-none text-[10.5px] text-ink-500">查看技术细节</summary>
        <div className="mt-1 text-[10.5px] leading-5 text-ink-500 whitespace-pre-wrap" data-failure-raw>
          {view.detail}
        </div>
      </details>
    </div>
  );
}

function ErrorLine({ text }: { text: string }) {
  return (
    <div className="rounded-lg px-3 py-2 text-[11.5px] break-words"
      style={{ background: 'rgba(var(--status-error-bg),0.08)', border: '1px solid rgba(var(--status-error-bg),0.3)', color: 'rgb(var(--status-error-fg))' }}>
      {text}
    </div>
  );
}
