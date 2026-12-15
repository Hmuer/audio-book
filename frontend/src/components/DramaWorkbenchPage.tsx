'use client';

import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import OutlineTab, { AssetGroup } from '@/components/DramaOutlineTab';
import EpisodeDrawer from '@/components/DramaEpisodeDrawer';
import DramaVolumesPanel from '@/components/DramaVolumesPanel';
import DramaPromptPanel, { PromptSummary } from '@/components/DramaPromptPanel';
import DramaShotChips from '@/components/DramaShotChips';
import DramaSeasonOverview from '@/components/DramaSeasonOverview';
import DramaContentEditor from '@/components/DramaContentEditor';
import DramaShotCandidates from '@/components/DramaShotCandidates';
import {
  api, errToLog, getToken,
  type DramaAsset, type DramaEpisode, type DramaScene, type DramaVoiceOption, type DramaEpisodeDetail, type DramaProjectDetail,
  type DramaShot, type DramaShotInput, type DramaStage, type DramaStatusResp,
  type DramaTask, type DramaUsageItem, type Voice,
} from '@/lib/api';
import { formatDateTime, relativeTime } from '@/lib/time';
import {
  STEPS, canRunStage, dramaErrInfo, episodeStatusMeta, explainConflict, fmtMoney,
  isBudgetExhausted, isShotDialogueFailed, isShotVideoReady, projectProgressPct, projectStatusMeta, shotStatusMeta,
  parseBlockedReason, shotsReadyRatio, stageLabel, stageReachedIndex, taskStatusMeta, toneChipStyle, videoStatusMeta,
  isProjectStage, assetKindLabel, roleTypeLabel, sourceLabel, isFieldLocked, stageActionLabel,
  GLOBAL_TABS, EPISODE_TABS, WORKSPACES, buildWorkbenchHash, resolvePromptView,
  takeCreationResult, type CreationSummary,
  type GlobalTabKey, type EpisodeTabKey, type WorkspaceKey,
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
function StepBar({ episode, videoActive, hasOutline }: {
  episode: DramaEpisode | null; videoActive: boolean; hasOutline: boolean;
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
                {isVideo && !videoActive && (
                  <span className="chip !py-0.5 !px-1.5 text-[9.5px]"
                    style={{ background: 'rgba(var(--status-muted-bg),0.14)', color: 'rgb(var(--status-muted-fg))' }}>
                    待配置视频模型
                  </span>
                )}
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
  // 默认停在第一阶段（大纲设定）：未生成大纲时后续阶段都不可执行
  const [tab, setTab] = useState<TabKey>(STEPS[0].stage);
  // 双工作区：全局（项目级）与单集制作；URL 带 globalTab 时落在全局工作区
  const [workspace, setWorkspace] = useState<WorkspaceKey>(globalTab ? 'global' : 'episode');
  const [gtab, setGtab] = useState<GlobalTabKey>(
    (GLOBAL_TABS.find(t => t.key === globalTab)?.key as GlobalTabKey) || 'outline');
  // 当前卷号（URL 回位；未指定时按集号由后端卷信息推算，这里先存 URL 值）
  const [volSeq, setVolSeq] = useState<number | undefined>(vol);
  const [busyStage, setBusyStage] = useState<DramaStage | null>(null);
  const [confirm, setConfirm] = useState<null | { title: string; desc?: string; danger?: boolean; confirmText: string; onConfirm: () => void }>(null);
  const [mobileActionOpen, setMobileActionOpen] = useState(false);
  const [lightboxShot, setLightboxShot] = useState<DramaShot | null>(null);
  const [promptOpenId, setPromptOpenId] = useState<number | null>(null);
  // 出图候选 / blocked 放行面板：当前打开的镜
  const [candidateShot, setCandidateShot] = useState<DramaShot | null>(null);
  // 创建结果说明（画幅锁定 / 时长默认）：详情页创建后暂存，跳转过来读一次即清
  const [creation, setCreation] = useState<CreationSummary | null>(null);
  // 卷列表（内容编辑入口要判断卷是否有主键 id）
  const [volumeList, setVolumeList] = useState<any | null>(null);
  useEffect(() => {
    let on = true;
    api.dramaVolumes(id).then(r => { if (on) setVolumeList(r); }).catch(() => { if (on) setVolumeList(null); });
    return () => { on = false; };
  }, [id]);

  // 内容编辑入口：{ type, id, title, extra }
  const [contentTarget, setContentTarget] = useState<{ type: string; id: string; title: string; extra?: Record<string, unknown> } | null>(null);

  // ---- 分镜 HITL 编辑态 ----
  const [draftShots, setDraftShots] = useState<DramaShotInput[]>([]);
  const [shotsVersion, setShotsVersion] = useState(0);
  const [shotsDirty, setShotsDirty] = useState(false);
  const [savingShots, setSavingShots] = useState(false);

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
    setEpId(nextId);
    await loadEpisode(nextId);
    notifyDramaRefreshed();
  };

  /* ---------------- 阶段提交 ---------------- */
  const submitStage = useCallback(async (stage: DramaStage, opts?: { force?: boolean }) => {
    // outline 是项目级阶段，不需要集号；其余阶段必须有当前集
    const projectLevel = isProjectStage(stage);
    if (!projectLevel && !epId) { push('error', '请先创建一集'); return; }
    if (!projectLevel && shotsDirty) { push('error', '分镜表有未保存的修改', '请先保存分镜再执行该阶段'); return; }
    setBusyStage(stage);
    try {
      const r = await api.dramaStage(id, stage, projectLevel ? undefined : epId, { force: opts?.force });
      push('info', `已提交「${stageLabel(stage)}」`,
        r?.notice || '任务已入队，可在任务记录查看进度');
      await loadProject();
      if (epId && !projectLevel) await loadEpisode(epId);
      loadSide();
      notifyDramaRefreshed();
    } catch (e) {
      const info = dramaErrInfo(e);
      if (info.status === 409) {
        push('error', '无法提交该阶段', explainConflict(info.detail));
        loadProject().catch(() => {});
      } else if (info.status === 422) {
        // 旧项目/未生成大纲：后端返回「请先生成大纲与设定」→ 引导到大纲 Tab
        if (info.detail.includes('大纲')) {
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

  const unblock = async () => {
    try {
      await api.dramaUnblock(id);
      push('success', '已解除预算熔断');
      loadAll();
    } catch (e) {
      const info = dramaErrInfo(e);
      push('error', '解除失败', info.detail);
    }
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

  const regen = async (kind: 'image' | 'audio' | 'video', shot: DramaShot) => {
    try {
      if (kind === 'image') await api.dramaRegenShotImage(shot.id);
      else if (kind === 'audio') await api.dramaRegenShotAudio(shot.id);
      else await api.dramaRegenShotVideo(shot.id);
      push('info', `已提交第 ${shot.idx} 镜${kind === 'image' ? '重生成图' : kind === 'audio' ? '重配音' : '重生成视频'}`);
      await loadProject();
      if (epDetail) await loadEpisode(epDetail.id);
      loadSide();
    } catch (e) {
      const info = dramaErrInfo(e);
      push('error', '提交失败', info.status === 409 ? explainConflict(info.detail) : info.detail);
    }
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
  const canComposeFull = epStatus === 'video_ready' || epStatus === 'composed' || epStatus === 'exported';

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
    if (!hasOutline) return { ok: false, why: '请先生成「大纲设定」，才能生成每集剧本' };
    if (stage === 'video') {
      if (!videoActive) return { ok: false, why: '未配置视频模型' };
      if (epStatus !== 'voiced') return { ok: false, why: '需先完成配音' };
      return { ok: true };
    }
    if (stage === 'compose') {
      // 界面只保留完整版：未激活视频模型或本集未推进到视频就绪时不可提交，
      // 否则移动端吸底按钮会在无视频时提交 compose（后端兜底出图文版），形成间接入口
      if (!videoActive) return { ok: false, why: '未配置视频模型' };
      if (!canComposeFull) return { ok: false, why: '需先完成视频阶段' };
      return { ok: true };
    }
    if ((stage === 'assets' || stage === 'shots') && !imageActive) {
      return { ok: false, why: '请先在设置激活图片模型' };
    }
    if (!canRunStage(stage, currentEp)) {
      const need = stage === 'assets' ? '剧本' : stage === 'shots' ? '设定' : stage === 'tts' ? '分镜图' : '—';
      return { ok: false, why: need === '—' ? '前置阶段未完成' : `需先完成「${need}」` };
    }
    return { ok: true };
  };

  /* ---------------- 各 Tab 内容 ---------------- */
  // 大纲设定（项目级）：① 故事大纲 ② 人物小传 ③ 场景设计 ④ 道具设计
  // 全局工作区 · 总纲：仅①故事大纲 + 生成入口
  const tabOutline = (
    <OutlineTab
      view="outline"
      outline={outline}
      assets={project.assets || []}
      running={outlineRunning}
      enabled={stageEnabled('outline')}
      busy={busyStage === 'outline'}
      onGenerate={force => {
        if (force) {
          setConfirm({
            title: '重新生成大纲与设定？',
            desc: '会覆盖人物 / 场景 / 道具中未被你手动编辑（未锁定）的字段。已锁定的字段与各集已生成的分镜、图片、配音都会保留。',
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
      <div className="glass-panel p-4 sm:p-5 space-y-3">
        <div className="flex items-start justify-between gap-3 flex-wrap">
          <div className="min-w-0">
            <div className="text-[12.5px] font-semibold text-white">本集剧本（⑤ 分集）</div>
            <div className="text-[11px] text-ink-500 mt-0.5">
              {currentEp ? `第 ${currentEp.idx} 集` : '尚未创建集'}
              {epDetail?.duration_actual_sec ? ` · 实际时长 ${epDetail.duration_actual_sec}s` : ''}
              {' · '}分场 {epScenes.length} · 镜数 {shots.length}
            </div>
          </div>
          <StageButton stage="script" label={epStatus === 'draft' ? '生成本集剧本' : '重新生成剧本'} />
        </div>
        {!hasOutline && (
          <div className="rounded-lg px-3 py-2.5 text-[11.5px] leading-6 flex items-start gap-2 flex-wrap"
            style={{ background: 'rgba(var(--status-warn-bg),0.08)', border: '1px solid rgba(var(--status-warn-bg),0.3)', color: 'rgb(var(--status-warn-fg))' }}>
            <span className="flex-1 min-w-0">尚未生成大纲与设定：每集剧本依赖项目级的人物 / 场景 / 道具。请先在「大纲」Tab 生成大纲，再回来生成本集剧本。</span>
            <button className="btn-ghost !py-1 !px-2.5 text-[11px] shrink-0" onClick={() => setTab('outline')}>去生成大纲</button>
          </div>
        )}
        {(epDetail?.title || currentEp?.title) && <div className="text-[13.5px] text-white">{epDetail?.title || currentEp?.title}</div>}
        {epDetail?.synopsis && <div className="text-[12.5px] text-ink-600 leading-6 whitespace-pre-wrap">{epDetail.synopsis}</div>}
        {scriptMeta && (
          <div className="rounded-lg px-3 py-2.5 space-y-1.5"
            style={{ background: 'rgb(var(--ink-50))', border: '1px solid rgb(var(--ink-300))', borderRadius: 'var(--radius-sm)' }}>
            {scriptMeta.atmosphere && (
              <div className="text-[11.5px] text-ink-600"><span className="text-ink-500">核心氛围：</span>{String(scriptMeta.atmosphere)}</div>
            )}
            {Array.isArray(scriptMeta.beats) && scriptMeta.beats.length > 0 && (
              <div className="text-[11.5px] text-ink-600">
                <span className="text-ink-500">节拍：</span>
                {(scriptMeta.beats as string[]).map((b, i) => <span key={i} className="mr-2">·{b}</span>)}
              </div>
            )}
            {scriptMeta.hook && (
              <div className="text-[11.5px] text-ink-600"><span className="text-ink-500">本集钩子：</span>{String(scriptMeta.hook)}</div>
            )}
            {scriptMeta.carry_over && (
              <div className="text-[11.5px] text-ink-600"><span className="text-ink-500">承接上集：</span>{String(scriptMeta.carry_over)}</div>
            )}
          </div>
        )}
        {epDetail?.prev_summary && (
          <div className="text-[11.5px] text-ink-500 leading-6">
            <span className="text-ink-600">前情摘要：</span>{epDetail.prev_summary}
          </div>
        )}
        {epDetail?.error && <ErrorLine text={epDetail.error} />}
        {epScenes.length === 0 && shots.length === 0 && (
          <div className="py-8 text-center text-[12.5px] text-ink-500">还没有分场与分镜，点击右上「生成本集剧本」</div>
        )}
      </div>

      {/* ⑤ 分场正文 */}
      {epScenes.length > 0 && (
        <div className="glass-panel p-4 sm:p-5 space-y-2.5">
          <div className="flex items-center gap-2 flex-wrap">
            <div className="text-[12.5px] font-semibold text-white">分场正文</div>
            <span className="chip-soft chip !py-0.5">{epScenes.length} 场</span>
          </div>
          {epScenes.map(sc => {
            const sceneAsset = (project.assets || []).find(a => a.id === Number(sc.scene_asset_id));
            const names = (sc.characters || []).map(id =>
              (project.assets || []).find(a => a.id === Number(id))?.name || `#${id}`);
            return (
              <div key={sc.scene_no} className="surface !p-3 space-y-1.5" style={{ borderRadius: 'var(--radius-sm)' }}>
                <div className="flex items-center gap-2 flex-wrap text-[11.5px]">
                  <span className="font-mono text-white tabular-nums">{sc.scene_no}</span>
                  <span className="text-ink-600">{sceneAsset?.name || `场景 #${sc.scene_asset_id}`}</span>
                  <span className="text-ink-500">· {sc.time}</span>
                  <span className="text-ink-500">· 出场：{names.join('、') || '—'}</span>
                </div>
                <div className="text-[12px] text-ink-600 leading-6 whitespace-pre-wrap">{sc.content}</div>
              </div>
            );
          })}
        </div>
      )}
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
                <th className="px-2.5 py-2 font-medium w-12">台词</th>
              </tr>
            </thead>
            <tbody>
              {shots.map(s => (
                <tr key={s.id} className="border-b border-ink-300/40" style={{ height: 47 }}>
                  <td className="px-2.5 py-2 text-ink-500 tabular-nums">{s.idx}</td>
                  <td className="px-2.5 py-2 text-ink-500 font-mono hidden sm:table-cell">{s.scene_no || '—'}</td>
                  <td className="px-2.5 py-2 text-ink-700 max-w-[260px] truncate" title={s.scene_desc}>{s.scene_desc}</td>
                  <td className="px-2.5 py-2 hidden lg:table-cell"><DramaShotChips shot={s} /></td>
                  <td className="px-2.5 py-2 text-ink-600 tabular-nums hidden sm:table-cell">{s.duration_sec}s</td>
                  <td className="px-2.5 py-2 text-ink-600 hidden md:table-cell">{s.emotion || '—'}</td>
                  <td className="px-2.5 py-2 text-ink-600 hidden md:table-cell">{s.camera_move || '—'}</td>
                  <td className="px-2.5 py-2 text-ink-600 tabular-nums">{s.lines?.length || 0}</td>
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

  // ---- 内容编辑目标降级 ----
  // 卷纲：卷列表只返回 seq 没有主键 id；优先用真实 id，缺失时用卷序号当 target_id
  const volumeRows: any[] = (volumeList as any)?.items || [];
  const volumeRow = volumeRows.find((v: any) => Number(v?.seq) === Number(volSeq)) || volumeRows[0] || null;
  const volumeIdMissing = !volumeRow?.id;
  const volumeTargetId: string | number | undefined = volumeRow?.id ?? volumeRow?.seq ?? volSeq;

  // 角色卡：资产接口没有 states，无法拿 state 主键；缺失时退回资产 id 并标「默认状态」
  const stateTargetIdOf = (a: any): { id: string | number | undefined; hint: string } => {
    const st = Array.isArray(a?.states) && a.states.length ? a.states[0] : null;
    if (st?.id != null) return { id: st.id, hint: `状态：${st.label || '默认状态'}` };
    if (a?.default_state_id != null) return { id: a.default_state_id, hint: '默认状态' };
    return { id: a?.id, hint: '默认状态（资产接口未返回 state 主键，暂用资产 id）' };
  };

  // 内容编辑入口：七类内容（契约 §A.1），点开即进统一编辑器
  const openContent = (type: string, targetId: string | number, title: string, extra?: Record<string, unknown>) =>
    setContentTarget({ type, id: String(targetId), title, extra });

  const contentEntry = (
    label: string, type: string, targetId: string | number | undefined | null, hint: string,
    extra?: Record<string, unknown>,
  ) => (
    <div className="surface !p-3 flex items-center gap-2" style={{ borderRadius: 'var(--radius-sm)' }}>
      <div className="min-w-0">
        <div className="flex items-center gap-1.5">
          <span className="text-[12.5px] text-white">{label}</span>
          {/* 列表接口没有 stale 字段：只显示未知，不臆测（确定态在编辑器里按 GET 的 stale 显示） */}
          <span className="chip !py-0 !px-1.5 text-[10.5px] !h-[18px] !leading-[18px] align-middle"
            style={{ background: toneChipStyle('muted').background, color: toneChipStyle('muted').color }}
            title="列表接口未返回 stale 字段">待重生成：未知</span>
        </div>
        <div className="text-[10.5px] text-ink-500 truncate">{hint}</div>
      </div>
      <span className="flex-1" />
      <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]"
        disabled={!targetId} onClick={() => openContent(type, targetId!, label, extra)}>
        {targetId ? '编辑' : '暂无对象'}
      </button>
    </div>
  );

  const tabContentEditing = (
    <div className="space-y-3">
      <div className="glass-panel p-4 space-y-3">
        <div className="flex items-center gap-2 flex-wrap">
          <div className="text-[12.5px] font-semibold text-white">内容编辑</div>
          <span className="text-[11px] text-ink-500">七类内容共用一套编辑器：查看 / 编辑 / 保存 / 版本历史 / 回滚</span>
        </div>

        <div className="space-y-2">
          <div className="text-[11px] text-ink-500">全局</div>
          {contentEntry('全局大纲', 'project_outline', id, '保存后卷纲、集纲、剧本、分镜全部失效')}
          {contentEntry('卷纲', 'volume_outline', volumeTargetId,
            volumeTargetId ? `保存后本卷及之后卷的集失效${volumeIdMissing ? '（卷列表未返回主键 id，暂用卷序号）' : ''}` : '先选择一卷',
            volumeTargetId ? { volume_seq: Number(volumeRow?.seq ?? volSeq) } : undefined)}
        </div>

        <div className="space-y-2">
          <div className="text-[11px] text-ink-500">本集</div>
          {contentEntry('集纲', 'episode_outline', currentEp?.id, currentEp ? `第 ${currentEp.idx} 集` : '先选择一集')}
          {contentEntry('剧本', 'episode_script', currentEp?.id, currentEp ? `第 ${currentEp.idx} 集` : '先选择一集')}
        </div>

        <div className="space-y-2">
          <div className="text-[11px] text-ink-500">设定</div>
          {(assets || []).slice(0, 12).map((a: any) => (
            <div key={a.id} className="space-y-1">
              {contentEntry(`${a.name || '未命名'} · 设定`, 'asset_profile', a.id, a.kind || 'asset')}
              {contentEntry(`${a.name || '未命名'} · 角色卡描述`, 'asset_state',
                stateTargetIdOf(a).id, stateTargetIdOf(a).hint)}
            </div>
          ))}
          {(assets || []).length === 0 && <div className="text-[11px] text-ink-500">还没有资产</div>}
        </div>

        <div className="space-y-2">
          <div className="text-[11px] text-ink-500">分镜提示词（本集）</div>
          {(shots || []).slice(0, 12).map((s: any) => (
            <div key={s.id}>
              {contentEntry(`第 ${s.idx} 镜 · 分镜提示词`, 'shot_prompts', s.id,
                `${s.shot_size || '未知'} · ${(s.scene_desc || '').slice(0, 18)}`)}
            </div>
          ))}
          {(shots || []).length === 0 && <div className="text-[11px] text-ink-500">本集还没有分镜</div>}
        </div>
      </div>
    </div>
  );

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
          <StageButton stage="assets" label={characters.length || scenes.length ? '重新生成定妆图' : '生成定妆图'} />
        </div>
        {!imageActive && <WarnLine text="请先在「系统 → 设置」激活图片模型，否则无法生成定妆图。" />}
        <div className="text-[10.5px] text-ink-500 mt-1">
          道具不出定妆图，只以文字锚参与出图；修改文字设定请到「大纲」Tab。
        </div>
        {assets.length === 0 && (
          <div className="py-8 text-center text-[12.5px] text-ink-500">
            还没有设定：请先在「大纲」Tab 生成大纲与设定
          </div>
        )}
      </div>

      {/* 角色 */}
      {characters.length > 0 && (
        <AssetGroup title="角色" count={characters.length}>
          {characters.map(a => (
            <AssetCard
              key={a.id} asset={a} aspect={project.aspect_ratio} voices={voices}
              onRegen={() => setConfirm({
                title: `重新生成「${a.name}」定妆图？`,
                desc: '会换一个 seed 重新出图（不影响其他资产）。',
                confirmText: '重新生成',
                onConfirm: async () => {
                  setConfirm(null);
                  try {
                    await api.dramaRegenAssetImage(a.id);
                    push('info', '已提交重新出图', '稍后刷新查看');
                    setTimeout(() => { loadProject().catch(() => {}); }, 2500);
                  } catch (e) { push('error', '提交失败', errMsg(e)); }
                },
              })}
              onSaveVoice={async v => {
                try {
                  await api.dramaPatchAsset(a.id, { voice_id: v || '' });
                  push('success', `已绑定音色：${v || '默认'}`);
                  loadProject();
                } catch (e) { push('error', '保存音色失败', errMsg(e)); }
              }}
              push={push}
            />
          ))}
        </AssetGroup>
      )}

      {/* 场景 */}
      {scenes.length > 0 && (
        <AssetGroup title="场景" count={scenes.length}>
          {scenes.map(a => (
            <AssetCard
              key={a.id} asset={a} aspect={project.aspect_ratio} voices={voices}
              onRegen={() => setConfirm({
                title: `重新生成「${a.name}」场景图？`,
                desc: '会换一个 seed 重新出图（不影响其他资产）。',
                confirmText: '重新生成',
                onConfirm: async () => {
                  setConfirm(null);
                  try {
                    await api.dramaRegenAssetImage(a.id);
                    push('info', '已提交重新出图', '稍后刷新查看');
                    setTimeout(() => { loadProject().catch(() => {}); }, 2500);
                  } catch (e) { push('error', '提交失败', errMsg(e)); }
                },
              })}
              onSaveVoice={async () => { /* 场景无音色 */ }}
              push={push}
            />
          ))}
        </AssetGroup>
      )}

      {/* 道具（不出图） */}
      {props.length > 0 && (
        <AssetGroup title="道具" count={props.length} note="只显示文字设定，不出定妆图">
          {props.map(a => (
            <AssetCard
              key={a.id} asset={a} aspect={project.aspect_ratio} voices={[]}
              noImage
              onRegen={() => { /* 道具无出图入口 */ }}
              onSaveVoice={async () => { /* 道具无音色 */ }}
              push={push}
            />
          ))}
        </AssetGroup>
      )}
    </div>
  );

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
            <StageButton stage="shots" label={shots.length ? '重新生成本集分镜图' : '生成本集分镜图'} />
          </div>
        </div>
        {!imageActive && <WarnLine text="请先在「系统 → 设置」激活图片模型，否则无法生成分镜图。" />}
        {shots.length === 0 && <div className="py-8 text-center text-[12.5px] text-ink-500">还没有分镜，请先生成剧本</div>}
      </div>

      {shots.length > 0 && (
        <>
          {/* 画廊：卡面只露 2 行中文描述，展开看双语 prompt 三段 */}
          <div className="glass-panel p-3.5">
            <div className="text-[12px] font-semibold text-white mb-2.5">画廊</div>
            <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 xl:grid-cols-5 gap-2.5">
              {shots.map(s => (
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
                  {/* 卡面摘要：最多 2 行，不平铺全文 */}
                  <PromptSummary text={resolvePromptView(s).sections.find(x => x.key === 'content')?.text ?? null} />
                  <div className="flex items-center gap-1">
                    <button type="button" className="btn-ghost flex-1 !py-0.5 !px-1.5 text-[10.5px]"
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
                  </div>
                </div>
              ))}
            </div>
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
          <StageButton stage="tts" label={shots.some(s => s.audio_status === 'ready') ? '重新生成本集配音' : '生成本集配音'} />
        </div>
        <div className="text-[10.5px] text-ink-500 mt-1">台词按角色绑定音色合成；旁白用项目旁白音色。改动台词后重跑只重配 stale 镜。</div>
      </div>

      {shots.length === 0 ? (
        <div className="glass-panel py-10 text-center text-[12.5px] text-ink-500">还没有分镜，请先生成剧本与分镜图</div>
      ) : (
        <div className="space-y-2">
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
        <div className="glass-panel py-10 text-center text-[12.5px] text-ink-500">还没有分镜</div>
      ) : (
        <div className="space-y-2">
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
      />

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
          push={push} />
      )}

      {/* 统一内容编辑器（七类内容，契约 §A/§B） */}
      {contentTarget && (
        <DramaContentEditor
          targetType={contentTarget.type} targetId={contentTarget.id} title={contentTarget.title}
          extraPatch={contentTarget.extra}
          onClose={() => setContentTarget(null)}
          onSaved={() => { void loadAll(); }}
          push={push} />
      )}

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
          <button className="btn-ghost !py-1 !px-2.5 text-[11.5px]" onClick={unblock}>解除熔断</button>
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
            <EpisodeDrawer
              dramaId={id}
              currentVol={volSeq}
              currentEp={currentEp?.idx}
              onSelect={async ({ vol: v, ep: eIdx, epId }) => {
                setVolSeq(v);
                await switchEpisode(epId);
                syncHash({ vol: v, ep: eIdx, stage: tab });
              }}
            />
          )}
        </div>

        {workspace === 'episode' && (
          <>
            <StepBar episode={epDetail} videoActive={videoActive} hasOutline={hasOutline} />
            <div className="flex items-center gap-2 flex-wrap">
              {currentEp ? (
                <span className="text-[11px] text-ink-500">
                  第 {currentEp.idx} 集 · <Chip {...episodeStatusMeta(epStatus)} />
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

      {/* 阶段 Tab + 内容（桌面左 2/3）+ 右栏 */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-5 items-start">
        <div className="lg:col-span-2 space-y-4 min-w-0">
          <div className="glass-panel !p-1.5 overflow-x-auto">
            <div className="flex items-center gap-1 py-0.5">
              {workspace === 'global'
                ? GLOBAL_TABS.map(t => (
                    <button key={t.key} onClick={() => { setGtab(t.key); syncHash({ globalTab: t.key }); }}
                      className={`tab-indicator ${gtab === t.key ? 'text-white' : 'text-ink-500 hover:text-ink-800'}`}
                      style={gtab === t.key ? { background: 'rgb(var(--brand-600))' } : undefined}>{t.label}</button>
                  ))
                : EPISODE_TABS.map(t => (
                    <button key={t.key} onClick={() => { setTab(t.key as TabKey); syncHash({ vol: volSeq, ep: currentEp?.idx, stage: t.key }); }}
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
              : gtab === 'volumes' ? <DramaVolumesPanel dramaId={id} />
                : gtab === 'overview' ? <DramaSeasonOverview episodes={project.episodes || []} />
                  : gtab === 'content' ? tabContentEditing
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
              {narratorUnavailable ? (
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
            onClick={() => submitStage(primaryStage)}>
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
                  onClick={() => { setTab(s.stage); setMobileActionOpen(false); }}>{s.tab}</button>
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
    return (
      <button type="button"
        className={`${base} ${size} shrink-0`}
        disabled={!s.ok || !!busyStage}
        title={s.why}
        onClick={() => submitStage(stage)}>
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
        {shots.length === 0 && <div className="px-4 py-8 text-center text-[12px] text-ink-500">暂无分镜</div>}
      </div>
    </div>
  );
}

/* ============================ 成片产物 ============================ */
function ComposeOutputs({ ep, projectTitle, videoActive, canFull, push }: {
  ep: DramaEpisode | null;
  projectTitle?: string;
  videoActive: boolean;
  canFull: boolean;
  push: (t: Toast['type'], title: string, desc?: string) => void;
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
              : <button type="button" className="btn-ghost w-full !py-1.5 text-[11.5px]" onClick={loadPreview}>加载预览</button>}
            <button type="button" className="btn-primary w-full !py-1.5 text-[11.5px]"
              disabled={dlBusy} onClick={download}>
              {dlBusy ? '准备下载…' : '下载完整版 MP4'}
            </button>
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
function AssetCard({ asset, aspect, voices, onRegen, onSaveVoice, push, noImage }: {
  asset: DramaAsset;
  aspect: string;
  voices: Voice[];
  onRegen: () => void;
  onSaveVoice: (voiceId: string) => Promise<void>;
  push: (t: Toast['type'], title: string, desc?: string) => void;
  /** 道具：不出定妆图，只显示文字设定 */
  noImage?: boolean;
}) {
  const [voice, setVoice] = useState(asset.voice_id || '');
  const [desc, setDesc] = useState(String(asset.desc_json?.locked_prompt || ''));
  const [savingDesc, setSavingDesc] = useState(false);
  const [showDesc, setShowDesc] = useState(false);
  const [ttsBusy, setTtsBusy] = useState(false);
  const [audioUrl, setAudioUrl] = useState<string | null>(null);
  const audioRef = useRef<string | null>(null);

  useEffect(() => () => { if (audioRef.current) URL.revokeObjectURL(audioRef.current); }, []);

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
          <span className="text-[11px] text-ink-500">道具不出定妆图</span>
        </div>
      ) : (
        <AssetImage asset={asset} aspect={aspect} />
      )}
      <div className="flex items-center gap-2 min-w-0">
        <span className="text-[13px] font-medium text-white truncate">{asset.name}</span>
        <Chip label={assetKindLabel(asset.kind)} tone={asset.kind === 'character' ? 'cold' : asset.kind === 'scene' ? 'ok' : 'muted'} />
        {asset.role_type && (
          <span className="chip-soft chip !py-0.5">{roleTypeLabel(asset.kind, asset.role_type)}</span>
        )}
        {asset.gender && <span className="text-[10.5px] text-ink-500">{asset.gender === 'female' ? '女' : asset.gender === 'male' ? '男' : ''}</span>}
      </div>

      {showDesc ? (
        <div className="space-y-1.5">
          <textarea className="textarea w-full !min-h-[70px] text-[11px] leading-5" value={desc}
            onChange={e => setDesc(e.target.value)} placeholder="外观锚描述（locked_prompt），用于分镜一致性" />
          <div className="flex items-center gap-2">
            <button className="btn-ghost !py-0.5 !px-2 text-[10.5px]" onClick={() => setShowDesc(false)}>收起</button>
            <button className="btn-primary !py-0.5 !px-2 text-[10.5px]" disabled={savingDesc}
              onClick={async () => {
                setSavingDesc(true);
                try {
                  await api.dramaPatchAsset(asset.id, { desc_json: { locked_prompt: desc } });
                  push('success', '设定已保存');
                  setShowDesc(false);
                } catch (e) { push('error', '保存失败', errMsg(e)); }
                finally { setSavingDesc(false); }
              }}>{savingDesc ? '保存中…' : '保存'}</button>
          </div>
        </div>
      ) : (
        <button className="text-[11px] text-left w-full truncate underline underline-offset-2"
          style={{ color: 'rgb(var(--ink-500))' }} onClick={() => setShowDesc(true)}
          title={String(asset.desc_json?.locked_prompt || '')}>
          {String(asset.desc_json?.locked_prompt || '（无设定描述，点击添加）')}
        </button>
      )}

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
        <button className="btn-ghost w-full !py-1 text-[11.5px]" onClick={onRegen}>重新生成定妆图</button>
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

function ErrorLine({ text }: { text: string }) {
  return (
    <div className="rounded-lg px-3 py-2 text-[11.5px] break-words"
      style={{ background: 'rgba(var(--status-error-bg),0.08)', border: '1px solid rgba(var(--status-error-bg),0.3)', color: 'rgb(var(--status-error-fg))' }}>
      {text}
    </div>
  );
}
