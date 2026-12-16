'use client';

import { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  api,
  errToLog,
  fetchMediaObjectUrl,
  ProjectDetailResp,
  BuildListItem,
  BuildDetailResp,
  BuildStatusResp,
  BuildEstimateResp,
  ProjectUsageResp,
  DialogueLine,
  Voice,
  CharacterWithVoice,
  ChapterSummary,
  ChapterDetail,
  QueueSnapshot,
  ZipShard,
} from '@/lib/api';
import { parseTime, relativeTime, fmtElapsed } from '@/lib/time';
import { normalizeGender } from '@/lib/voiceUtils';
import VoicePicker from './VoicePicker';
import AudioPlayerBar, { AudioPlayerHandle, PlayerSlotProps, PlayerTrack } from './AudioPlayerBar';
import ChapterPlaylist, { PlaylistItem } from './ChapterPlaylist';
import { StatusBadge } from './ProjectListPage';

type Tab = 'overview' | 'chapters' | 'voices' | 'builds' | 'settings';

// ---------- 标签（tags）工具 ----------
// 后端 Project.tags 是「逗号分隔的字符串」（DB 列 String(256)，schema `str | None`），
// **不是数组**。历史上前端按 `string[]` 处理，造成两个缺陷：
//   1) 保存时提交数组 → Pydantic 校验失败 → 项目设置页点保存必然 422；
//   2) 详情页对字符串调 `.map()` → TypeError → 白屏。
// 统一约定：与后端交互一律用字符串；仅在展示/编辑时转数组。
// F-5：分批渲染的每批条数（章节列表 / 构建产物列表）。
// 数千章规模下一性渲染全部节点会明显卡顿，且会让音频签发的请求数爆炸。
const CHAPTERS_PAGE_SIZE = 60;

function splitTags(tags: string | null | undefined): string[] {
  if (!tags) return [];
  return tags
    .split(/[,，]/)
    .map(s => s.trim())
    .filter(Boolean);
}

/** 把用户输入的标签串规范化为后端要求的逗号分隔字符串（空则返回 ''）。 */
function normalizeTagsInput(input: string): string {
  return splitTags(input).join(',');
}

const TAB_LABELS: { key: Tab; label: string; icon: JSX.Element }[] = [
  {
    key: 'overview',
    label: '概览',
    icon: <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><rect x="3" y="3" width="7" height="9" rx="1.5"/><rect x="14" y="3" width="7" height="5" rx="1.5"/><rect x="14" y="12" width="7" height="9" rx="1.5"/><rect x="3" y="16" width="7" height="5" rx="1.5"/></svg>,
  },
  {
    key: 'chapters',
    label: '章节',
    icon: <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M4 19.5v-15A2.5 2.5 0 0 1 6.5 2H20v20H6.5a2.5 2.5 0 0 1 0-5H20"/></svg>,
  },
  {
    key: 'voices',
    label: '音色',
    icon: <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2"/><line x1="12" y1="19" x2="12" y2="22"/></svg>,
  },
  {
    key: 'builds',
    label: '构建',
    icon: <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/><polyline points="3.27 6.96 12 12.01 20.73 6.96"/><line x1="12" y1="22.08" x2="12" y2="12"/></svg>,
  },
  {
    key: 'settings',
    label: '设置',
    icon: <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1 0 2.83 2 2 0 0 1-2.83 0l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83 0 2 2 0 0 1 0-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 0-2.83 2 2 0 0 1 2.83 0l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 0 2 2 0 0 1 0 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>,
  },
];

function formatSize(bytes: number | null | undefined): string {
  if (bytes == null) return '—';
  if (bytes >= 1024 * 1024) return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${bytes} B`;
}
function formatDuration(sec: number | null | undefined): string {
  if (sec == null) return '—';
  const rounded = Math.round(sec);
  const m = Math.floor(rounded / 60);
  const s = rounded % 60;
  return `${m}分${s}秒`;
}
function formatMs(ms: number | null | undefined): string {
  if (ms == null) return '';
  if (ms >= 60000) return `${(ms / 60000).toFixed(1)}m`;
  return `${(ms / 1000).toFixed(1)}s`;
}

export default function ProjectDetailPage({
  projectId,
  voices,
}: {
  projectId: string;
  voices: Voice[];
}) {
  const [project, setProject] = useState<ProjectDetailResp | null>(null);
  const [builds, setBuilds] = useState<BuildListItem[]>([]);
  const [tab, setTab] = useState<Tab>('overview');
  const [err, setErr] = useState<string | null>(null);

  const audioRef = useRef<HTMLAudioElement | null>(null);
  const [playingKey, setPlayingKey] = useState<string | null>(null);
  const [playerTrack, setPlayerTrack] = useState<PlayerTrack | null>(null);
  const [playerPlaying, setPlayerPlaying] = useState(false);
  const [playerLoadingId, setPlayerLoadingId] = useState<string | null>(null);
  const playerRef = useRef<AudioPlayerHandle | null>(null);
  const [loadingVoice, setLoadingVoice] = useState<string | null>(null);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const previewRequestRef = useRef(0);

  // 播放器只挂在「构建详情」里（构建信息与章节列表之间），离开「构建」页签时
  // 音频随组件卸载停止；这里把暂停态同步回章节行的按钮。
  // 注意：必须在 `if (loading) return ...` 之前调用，否则 Hook 顺序不一致。
  useEffect(() => {
    if (tab !== 'builds') setPlayerPlaying(false);
  }, [tab]);

  const narratorDefault = useMemo(
    () => voices.find(v => normalizeGender(v) === (project?.book_category === '女频' ? '女声' : '男声')) || voices[0],
    [voices, project?.book_category]
  );

  const reload = async () => {
    setErr(null);
    try {
      const [detail, bl] = await Promise.all([
        api.projectGet(projectId),
        api.buildList(projectId),
      ]);
      setProject(detail);
      setBuilds(
        [...bl].sort(
          (a, b) =>
            parseTime(b.created_at).getTime() - parseTime(a.created_at).getTime()
        )
      );
    } catch (e: any) {
      setErr(String(e?.message || e));
    }
  };

  useEffect(() => {
    reload();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectId]);

  const preparing = project?.status === 'preparing';
  useEffect(() => {
    if (!preparing) return;
    const timer = setInterval(() => {
      reload();
    }, 2000);
    return () => clearInterval(timer);
  }, [preparing, projectId]);

  // 音频只属于「构建」页；离开构建页时关闭底部播放器，避免在阅读页误播。
  useEffect(() => {
    if (tab === 'builds') return;
    playerRef.current?.pause();
    setPlayerTrack(null);
    setPlayerPlaying(false);
  }, [tab]);

  const playingKeyRef = useRef<string | null>(null);
  // 音色试听走 Blob URL（/media 需鉴权头，而 <audio src> 带不上）—— 需手动释放
  const previewObjUrlRef = useRef<string | null>(null);

  const revokePreviewObjUrl = () => {
    if (previewObjUrlRef.current) {
      URL.revokeObjectURL(previewObjUrlRef.current);
      previewObjUrlRef.current = null;
    }
  };

  // 卸载时释放最后一次试听的 Blob URL
  useEffect(() => () => revokePreviewObjUrl(), []);

  const stopPlayback = () => {
    if (audioRef.current) {
      audioRef.current.onended = null;
      audioRef.current.onerror = null;
      try { audioRef.current.pause(); } catch {}
      try { audioRef.current.currentTime = 0; } catch {}
    }
    revokePreviewObjUrl();
    playingKeyRef.current = null;
    setPlayingKey(null);
  };
  const playUrl = (key: string, url: string) => {
    if (!audioRef.current) return;
    // 标记"当前要播放哪个 key"，即使 onended 从旧 src 回来也不会误清除
    playingKeyRef.current = key;
    setPlayingKey(key);
    // 重新绑定事件：每次都指向同一个 ref，避免旧 handler 清理新 key
    audioRef.current.onended = () => {
      // 只有当结束的是"当前正在播放的 key"时才清理
      if (playingKeyRef.current === key) {
        playingKeyRef.current = null;
        setPlayingKey(null);
      }
    };
    audioRef.current.onerror = () => {
      if (playingKeyRef.current === key) {
        playingKeyRef.current = null;
        setPlayingKey(null);
        if (key.startsWith('voice_')) setPreviewError('音色试听播放失败');
      }
    };
    audioRef.current.src = url;
    audioRef.current.play().catch(() => {
      // play() Promise rejected（自动播放策略/跨域/格式不支持）
      if (playingKeyRef.current === key) {
        playingKeyRef.current = null;
        setPlayingKey(null);
        if (key.startsWith('voice_')) setPreviewError('音色试听播放失败，请检查浏览器音频权限');
      }
    });
  };
  const togglePlay = (key: string, url: string | null) => {
    if (!url) return;
    if (playingKeyRef.current === key) {
      stopPlayback();
      return;
    }
    stopPlayback();
    playUrl(key, url);
  };

  const playChapter = async (buildId: string | null, item: PlaylistItem) => {
    if (!buildId) return;
    if (playerTrack?.id === item.id) {
      playerRef.current?.toggle();
      return;
    }
    // 章节播放与音色试听共用页面里的声音，切换时先停掉试听/旧章节。
    stopPlayback();
    playerRef.current?.pause();
    setPlayerLoadingId(item.id);
    try {
      const src = await api.buildChapterAudioUrl(projectId, buildId, item.chapterIdx);
      setPlayerTrack({
        id: item.id,
        title: item.title,
        subtitle: item.meta,
        src,
        buildId,
        chapterIdx: item.chapterIdx,
        // 播放器标题旁的小圆点用这本书的封面主色，作为「当前是哪本书」的身份色。
        accent: project?.cover_color ?? null,
      });
    } catch (e: any) {
      alert(`播放失败: ${e?.message || e}`);
    } finally {
      setPlayerLoadingId(null);
    }
  };

  const refreshPlayerSrc = async (track: PlayerTrack): Promise<string | null> => {
    if (!track.buildId || track.chapterIdx == null) return null;
    try {
      return await api.buildChapterAudioUrl(projectId, track.buildId, track.chapterIdx);
    } catch {
      return null;
    }
  };

  const downloadChapterMp3 = async (buildId: string | null, idx: number) => {
    if (!buildId) return;
    try {
      const url = await api.buildChapterDownload(projectId, buildId, idx);
      const a = document.createElement('a');
      a.href = url;
      a.download = '';
      a.click();
    } catch (e: any) {
      alert(`下载失败: ${e?.message || e}`);
    }
  };

  const downloadChapterLrc = async (buildId: string | null, idx: number) => {
    if (!buildId) return;
    try {
      const { filename, content } = await api.buildChapterLrc(projectId, buildId, idx);
      const blob = new Blob([content], { type: 'text/plain;charset=utf-8' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = filename;
      a.click();
      URL.revokeObjectURL(url);
    } catch (e: any) {
      alert(`歌词生成失败: ${e?.message || e}`);
    }
  };

  const togglePreviewVoice = async (voiceId: string, text: string, speed: number) => {
    const key = `voice_${voiceId}`;
    const requestId = ++previewRequestRef.current;
    if (playingKeyRef.current === key) {
      stopPlayback();
      return;
    }
    stopPlayback();
    setPreviewError(null);
    setLoadingVoice(voiceId);
    try {
      const r = await api.preview(text.slice(0, 80), voiceId, speed);
      // /media 挂载点要求鉴权，而 <audio src> 无法携带请求头 → 先取字节转 Blob URL，
      // 否则直接塞 /media/xxx.mp3 会 401（试听全线播不出）
      const objUrl = await fetchMediaObjectUrl(r.audio_url);
      if (requestId !== previewRequestRef.current) {
        URL.revokeObjectURL(objUrl);
        return;
      }
      revokePreviewObjUrl();
      previewObjUrlRef.current = objUrl;
      playUrl(key, objUrl);
    } catch (e: any) {
      if (requestId === previewRequestRef.current) {
        setPreviewError(`音色试听失败：${e?.message || e}`);
      }
    } finally {
      if (requestId === previewRequestRef.current) setLoadingVoice(null);
    }
  };

  const dismissPreview = () => {
    previewRequestRef.current += 1;
    setLoadingVoice(null);
    setPreviewError(null);
    stopPlayback();
  };

  const goBack = () => {
    window.location.hash = '#/audiobooks';
  };

  const loading = project === null;

  if (loading) {
    return (
      <div className="glass-panel text-center py-16 text-ink-600">
        <div className="inline-block w-8 h-8 border-[3px] border-brand-500 border-t-transparent rounded-full animate-spin mb-3" />
        <div className="text-sm">加载项目详情…</div>
      </div>
    );
  }

  const playerSlot: PlayerSlotProps = {
    track: playerTrack,
    playerRef,
    onClose: () => { setPlayerTrack(null); setPlayerPlaying(false); },
    onPlayingChange: setPlayerPlaying,
    onNeedNewSrc: refreshPlayerSrc,
    onDownload: t => downloadChapterMp3(t.buildId ?? null, t.chapterIdx ?? 0),
  };

  return (
    <section className="animate-fade-in">
      <audio ref={audioRef} className="hidden" />

      {err && (
        <div className="rounded-lg px-4 py-3 text-sm flex items-center gap-3 mb-5"
          style={{
            border: '1px solid rgb(var(--status-error-bg))',
            background: 'rgb(var(--status-error-bg))',
            color: 'rgb(var(--status-error-fg))',
          }}>
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" className="shrink-0"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12" y2="16"/></svg>
          <span className="flex-1 min-w-0">{err}</span>
          <button className="btn-ghost !py-1 !px-2.5 text-xs" onClick={reload}>重试</button>
        </div>
      )}

      {/* ============ Header ============ */}
      <div className="glass-panel p-5 sm:p-6 relative overflow-hidden mb-5">
        <div className="flex items-center justify-between gap-3 flex-wrap relative">
          <div className="flex items-center gap-3 min-w-0 flex-1">
            <button
              className="btn-ghost shrink-0 !px-2.5 !py-2"
              onClick={goBack}
              title="返回项目列表"
            >
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round"><path d="m15 18-6-6 6-6"/></svg>
            </button>
            <div className="min-w-0">
              <div className="flex items-center gap-2 flex-wrap">
                <h2 className="headline text-xl sm:text-2xl truncate">
                  {project!.name}
                </h2>
                <StatusBadge status={project!.status} />
              </div>
              <div className="text-xs text-ink-500 mt-1 flex flex-wrap items-center gap-x-2">
                {project!.book_title && project!.book_title !== project!.name && (
                  <span>{project!.book_title}</span>
                )}
                {project!.source_filename && (
                  <span className="inline-flex items-center gap-1">
                    {(project!.book_title && project!.book_title !== project!.name) ? '·' : ''}
                    <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" className="shrink-0"><path d="M14.5 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7.5L14.5 2z"/><polyline points="14 2 14 8 20 8"/></svg>
                    {project!.source_filename}
                  </span>
                )}
                {(!project!.book_title || project!.book_title === project!.name) && !project!.source_filename && project!.chapter_count > 0 && (
                  <span>{project!.chapter_count} 章</span>
                )}
                {((project!.book_title && project!.book_title !== project!.name) || project!.source_filename) && project!.chapter_count > 0 && (
                  <span> · {project!.chapter_count} 章</span>
                )}
              </div>
            </div>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            <button className="btn-ghost !py-2" onClick={reload}>
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M3 12a9 9 0 0 1 15-6.7L21 8"/><path d="M21 3v5h-5"/><path d="M21 12a9 9 0 0 1-15 6.7L3 16"/><path d="M3 21v-5h5"/></svg>
              刷新
            </button>
          </div>
        </div>
      </div>

      {/* ============ 顶部水平 Tab + 下方内容 ============ */}
      <div className="space-y-5">
        {/* 水平 Tab 导航条 */}
        <nav className="glass-panel !p-1.5 overflow-x-auto">
          <div className="flex items-center gap-1 py-0.5 min-w-0">
            {TAB_LABELS.map(t => {
              const active = tab === t.key;
              return (
                <button
                  key={t.key}
                  onClick={() => setTab(t.key)}
                  className={`flex items-center gap-2 px-3.5 py-2 text-sm font-medium whitespace-nowrap transition-all duration-200
                    ${active
                      ? 'text-white bg-brand-600 border border-brand-700'
                      : 'text-ink-600 hover:text-ink-800 hover:bg-ink-200 border border-transparent'
                    }`}
                  style={{ borderRadius: 'var(--radius-sm)' }}
                >
                  <span className={active ? 'text-white' : ''}>{t.icon}</span>
                  <span>{t.label}</span>
                </button>
              );
            })}
          </div>
        </nav>

        {/* 内容区 */}
        <div className="space-y-5">
          {tab === 'overview' && (
            <OverviewTab project={project!} buildRunning={builds.some(b => isBuildRunning(b.status))}
              onTab={setTab} onReload={reload} />
          )}
          {tab === 'chapters' && (
            <ChaptersTab project={project!} />
          )}
          {tab === 'voices' && (
            <VoicesTab
              project={project!}
              voices={voices}
              narratorDefault={narratorDefault}
              playingKey={playingKey}
              loadingVoice={loadingVoice}
              previewError={previewError}
              onPreviewVoice={togglePreviewVoice}
              onReload={reload}
            />
          )}
          {tab === 'builds' && (
            <BuildsTab
              player={playerSlot}
              projectId={projectId}
              project={project!}
              builds={builds}
              voices={voices}
              narratorDefault={narratorDefault}
              playingKey={playingKey}
              loadingVoice={loadingVoice}
              previewError={previewError}
              onPreviewVoice={togglePreviewVoice}
              onDismissPreview={dismissPreview}
              onPlayChapter={playChapter}
              onDownloadMp3={downloadChapterMp3}
              onDownloadLrc={downloadChapterLrc}
              activeTrackId={playerTrack?.id ?? null}
              playerPlaying={playerPlaying}
              playerLoadingId={playerLoadingId}
              onReload={reload}
            />
          )}
          {tab === 'settings' && (
            <SettingsTab project={project!} voices={voices} onReload={reload} />
          )}
        </div>
      </div>

    </section>
  );
}

// =================== Overview Tab ===================

/**
 * H-15：服务器时钟校准（时钟偏移模型，H-27 改为限速吸收）。
 *
 * 后端 get_project 每次轮询都返回新鲜的 server_now_ms（响应层现算现盖）。
 * 收到时计算「目标偏移 = 服务器时刻 - 本地时刻」，此后用本地时钟外推。
 *
 * H-27（用户实测「刷新页面后还是跳秒」，2026-10-11 复现确证）：
 * 旧实现每次轮询把偏移**硬切**到新值。server_now_ms 是响应「生成时刻」，
 * 到前端渲染之间隔着网络传输 + JSON 解析 + React 调度（d），d 每轮不同
 * —— 两轮 d 的差值直接变成显示基线跳变（实测形态：wall +200ms 显示
 * +2000ms / -1000ms，即「先跳 2 再回 1」）。刷新页面后首轮响应链路
 * 最长（冷连接 + 首渲染 + 大响应体），与稳态轮的 d 差最大 → 跳秒最明显。
 *
 * 修复：offset 不再硬切，改**限速吸收**（每秒最多移动 250ms，类似 NTP
 * slew 模式）：
 *   - 显示每秒增量 ∈ [0.75s, 1.25s] → floor 秒位恒 +1，永不回退、永不跳 2
 *   - 冷启动的大偏差（1~2s）在几秒内平滑消化，肉眼无感
 *   - 真实时钟漂移（≪250ms/s）永远追得上，不会累积
 */
const SERVER_NOW_SLEW_MS_PER_SEC = 250;

function useServerNow(serverNowMs: number | null | undefined, active: boolean): number {
  const offsetRef = useRef<number | null>(null);     // 当前生效偏移（限速后）
  const targetRef = useRef<number | null>(null);     // 最新校准目标偏移
  const lastMoveRef = useRef<number>(0);             // 上次移动 offset 的时刻
  const prevServerNowRef = useRef<number | null | undefined>(undefined);

  // 渲染期同步更新：serverNowMs 变化时才重算目标偏移。
  // 每次渲染都重算会把 Date.now() 的增长「吃掉」，导致轮询间秒数冻结。
  if (serverNowMs !== prevServerNowRef.current) {
    prevServerNowRef.current = serverNowMs;
    if (serverNowMs != null) {
      targetRef.current = serverNowMs - Date.now();
      if (offsetRef.current == null) {
        // 首次校准：直接建立基线（此时无显示在跑，不存在跳变）
        offsetRef.current = targetRef.current;
        lastMoveRef.current = Date.now();
      }
    }
  }

  // 渲染期：offset 向 target 限速移动（H-27 slew）+ 秒位相位保护。
  // 移动量以真实流逝时间计算，tick(1s)/轮询(2s) 任意渲染节奏下速率恒定。
  if (offsetRef.current != null && targetRef.current != null) {
    const now = Date.now();
    const dt = now - lastMoveRef.current;
    if (dt > 0) {
      const maxMove = (dt / 1000) * SERVER_NOW_SLEW_MS_PER_SEC;
      const diff = targetRef.current - offsetRef.current;
      let move = Math.max(-maxMove, Math.min(maxMove, diff));
      // 相位保护：下帧显示 ≈ 本帧显示 + Δt(~1s tick) + move。
      //   加速方向（move>0）：frac + 1000 + move ≥ 2000 → 秒位跳 +2（44→46），
      //     钳到 move < 1000 - frac → 秒位恒 +1
      //   减速方向（move<0）：frac + 1000 + move < 1000 → 秒位卡 +0（冻结），
      //     钳到 move > -frac → 秒位恒 +1
      // 被钳掉的量下一帧继续（frac 随真实时钟滑动，延后 ≤ 数百 ms）。
      const frac = ((now + offsetRef.current) % 1000 + 1000) % 1000;
      if (move > 0 && frac + 1000 + move >= 2000) {
        move = Math.max(0, 1000 - frac - 1);
      } else if (move < 0 && frac + 1000 + move < 1000) {
        move = -Math.max(0, frac - 1);
      }
      offsetRef.current += move;
      lastMoveRef.current = now;
    }
  }

  const [, tick] = useState(0);
  useEffect(() => {
    if (!active) return;
    const t = setInterval(() => tick(x => (x + 1) % 1000), 1000);
    return () => clearInterval(t);
  }, [active]);

  return Date.now() + (offsetRef.current ?? 0);
}

const STAGE_ICONS: Record<string, JSX.Element> = {
  start: <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z"/></svg>,
  split: <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><circle cx="6" cy="6" r="3"/><path d="M8.12 8.12 12 12"/><path d="M20 4 8.12 15.88"/><circle cx="6" cy="18" r="3"/><path d="M14.8 14.8 20 20"/></svg>,
  characters: <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M19 21v-2a4 4 0 0 0-4-4H9a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>,
  dedup: <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><polyline points="4 7 4 4 20 4 20 7"/><line x1="9" y1="20" x2="15" y2="20"/><line x1="12" y1="4" x2="12" y2="20"/></svg>,
  dialogues: <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>,
  // H-13：polish（润色纠错，POLISH_ENABLED 时出现）与 instructions（逐段语音指令）
  polish: <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M17 3a2.85 2.83 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5Z"/><path d="m15 5 4 4"/></svg>,
  instructions: <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M2 10v3"/><path d="M6 6v11"/><path d="M10 3v18"/><path d="M14 8v7"/><path d="M18 5v13"/><path d="M22 10v3"/></svg>,
  voice_recs: <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2"/></svg>,
  done: <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round"><polyline points="20 6 9 17 4 12"/></svg>,
};

const PIPELINE_STAGES = [
  { key: 'start',        label: '初始化' },
  { key: 'split',        label: '切分章节' },
  { key: 'polish',       label: '润色纠错' },
  { key: 'characters',   label: '角色识别' },
  { key: 'dedup',        label: '角色去重' },
  { key: 'dialogues',    label: '对白归属' },
  { key: 'instructions', label: '语音指令' },
  { key: 'voice_recs',   label: '音色推荐' },
  { key: 'done',         label: '完成' },
] as const;

function stageLabel(s?: string): string {
  if (s === 'cancelled') return '已取消';
  if (s === 'resume') return '断点续跑';
  if (s === 'partial') return '部分完成';
  const found = PIPELINE_STAGES.find(st => st.key === s);
  if (found) return found.label;
  return s ? `运行中（${s}）` : '运行中';
}

/**
 * H-13b：从 stage_timings 推断「正在执行的阶段」。
 *
 * 为什么不直接用 prog.stage：split / polish 在主流程写 stage 之前就已在跑
 * （后端只写 stage_timings，不敢动 stage —— stage 值是 checkpoint 续跑判断
 * 的依据），该期间 stage 停在 "start"，页面会一直卡在「初始化」而耗时却在跳。
 * 计时打点是每阶段开始/结束精确写的，比滞后的 stage 字段更准。
 *
 * 规则：按管线顺序取「最后一个有 started_ms 且无 elapsed_ms」的阶段。
 * 全部已完成 / 无计时数据 → null（退化用 prog.stage）。
 */
function inferRunningStage(prog: ProjectDetailResp['prepare_progress']): string | null {
  const t = prog?.stage_timings;
  if (!t) return null;
  let cur: string | null = null;
  for (const st of PIPELINE_STAGES) {
    const tm = t[st.key];
    if (tm && typeof tm.started_ms === 'number' && typeof tm.elapsed_ms !== 'number') {
      cur = st.key;
    }
  }
  return cur;
}

function PipelineTimeline({
  prog,
  serverNowMs,
}: {
  prog: ProjectDetailResp['prepare_progress'];
  /** H-13：服务器当前时刻（useServerNow 推算），算运行中阶段的实时耗时 */
  serverNowMs: number;
}) {
  // H-13b：优先用 stage_timings 推断运行阶段（split/polish 期间 stage 还停在
  // "start"，页面会卡在「初始化」）；无计时数据（老项目）退化用 prog.stage
  const displayStage = inferRunningStage(prog) ?? prog?.stage;
  const currentIdx = displayStage === 'partial'
    ? PIPELINE_STAGES.length - 1
    : displayStage ? PIPELINE_STAGES.findIndex(s => s.key === displayStage) : -1;
  return (
    <div className="flex items-center gap-0 overflow-x-auto pb-1">
      {PIPELINE_STAGES.map((st, i) => {
        const isDone = currentIdx > i || ((prog?.stage === 'done' || prog?.stage === 'partial') && i === PIPELINE_STAGES.length - 1);
        const isCurrent = currentIdx === i;
        const isFailed = isCurrent && !!prog?.last_error;
        // H-13：阶段耗时 —— elapsed_ms 有值（已完成）直接显示；
        // 只有 started_ms（正在跑）→ serverNow - started 实时跳动
        const timing = prog?.stage_timings?.[st.key];
        let elapsedMs: number | null = null;
        let running = false;
        if (timing) {
          if (typeof timing.elapsed_ms === 'number') {
            elapsedMs = timing.elapsed_ms;
          } else if (typeof timing.started_ms === 'number') {
            elapsedMs = serverNowMs - timing.started_ms;
            running = true;
          }
        }
        return (
          <div key={st.key} className="flex items-center shrink-0">
            <div className="flex flex-col items-center gap-1.5 px-2">
              <div
                className={`w-8 h-8 rounded-full grid place-items-center transition-all ${
                  isFailed ? 'bg-red-500/20 text-red-300 border border-red-500/40'
                  : isDone ? 'bg-emerald-500/20 text-emerald-300 border border-emerald-500/30'
                  // H-14：正在执行 —— 绿色态与灰色态交替闪烁（animate-blink-stage
                  // 的 keyframes 接管底色/边框/图标色，这里只补 border 宽度）
                  : isCurrent ? 'border animate-blink-stage'
                  : 'bg-ink-200 text-ink-500 border border-ink-300/70'
                }`}
              >
                {isFailed ? (
                  <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>
                ) : isDone ? (
                  STAGE_ICONS.done
                ) : (
                  STAGE_ICONS[st.key] ?? STAGE_ICONS.start
                )}
              </div>
              <span className={`text-[11px] whitespace-nowrap ${
                isDone || isCurrent ? 'text-ink-600' : 'text-ink-500'
              }`}>{st.label}</span>
              {/* H-13：阶段耗时（运行中实时跳动，便于直观看热点）。
                  H-14：进行中改绿色与节点闪烁同色系（原品牌紫与绿灰状态色不搭）。
                  H-16：无论有无耗时数据都渲染固定高度 span → 所有步骤等高对齐，
                  不会因为某步骤多一行耗时而比其他步骤高一截。 */}
              <span
                className={`text-[10px] h-[14px] leading-[14px] whitespace-nowrap tabular-nums ${
                  elapsedMs != null && running
                    ? 'text-emerald-300 font-medium'
                    : 'text-ink-500'
                }`}
                title={
                  elapsedMs != null
                    ? running
                      ? '该阶段正在执行，耗时实时增长'
                      : '该阶段总耗时'
                    : undefined
                }
              >
                {elapsedMs != null
                  ? running
                    ? `${fmtElapsed(elapsedMs)}…`
                    : fmtElapsed(elapsedMs)
                  : ''}
              </span>
            </div>
            {i < PIPELINE_STAGES.length - 1 && (
              <div className={`h-px w-6 ${isDone ? 'bg-emerald-500/40' : 'bg-ink-300/60'}`} />
            )}
          </div>
        );
      })}
    </div>
  );
}

function CoverPanel({ project, onReload }: { project: ProjectDetailResp; onReload: () => void }) {
  const [status, setStatus] = useState({
    status: project.cover_status || 'empty', progress: project.cover_progress || 0,
    error: project.cover_error || null,
  });
  const [url, setUrl] = useState<string | null>(null);
  const [version, setVersion] = useState(0);
  const [busy, setBusy] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    let active = true;
    let objectUrl: string | null = null;
    if (project.has_cover) {
      fetchMediaObjectUrl(`/api/projects/${project.project_id}/cover`)
        .then(next => { if (active) { objectUrl = next; setUrl(next); } else URL.revokeObjectURL(next); })
        .catch(e => { if (active) setStatus(s => ({ ...s, error: String(e?.message || e) })); });
    } else setUrl(null);
    return () => { active = false; if (objectUrl) URL.revokeObjectURL(objectUrl); };
  }, [project.project_id, project.has_cover, version]);

  useEffect(() => {
    if (status.status !== 'generating') return;
    const timer = window.setInterval(() => {
      api.projectCoverStatus(project.project_id).then(next => {
        setStatus({ status: next.status, progress: next.progress, error: next.error || null });
        if (next.status === 'done') { setVersion(v => v + 1); onReload(); }
      }).catch(e => setStatus({ status: 'failed', progress: 0, error: String(e?.message || e) }));
    }, 1500);
    return () => window.clearInterval(timer);
  }, [project.project_id, status.status, onReload]);

  const upload = async (file?: File) => {
    if (!file) return;
    setBusy(true);
    try {
      const next = await api.projectCoverUpload(project.project_id, file);
      setStatus({ status: next.status, progress: next.progress, error: null });
      setVersion(v => v + 1);
      await onReload();
    } catch (e: any) { setStatus(s => ({ ...s, error: String(e?.message || e) })); }
    finally { setBusy(false); if (fileRef.current) fileRef.current.value = ''; }
  };
  const generate = async () => {
    setBusy(true);
    try {
      const next = await api.projectCoverGenerate(project.project_id);
      setStatus({ status: next.status, progress: next.progress, error: null });
    } catch (e: any) { setStatus(s => ({ ...s, error: String(e?.message || e) })); }
    finally { setBusy(false); }
  };
  const remove = async () => {
    if (!window.confirm('确认删除当前封面吗？')) return;
    setBusy(true);
    try {
      const next = await api.projectCoverRemove(project.project_id);
      setStatus({ status: next.status, progress: 0, error: null });
      setUrl(null);
      await onReload();
    } catch (e: any) { setStatus(s => ({ ...s, error: String(e?.message || e) })); }
    finally { setBusy(false); }
  };
  const generating = status.status === 'generating';
  return (
    <div className="glass-panel flex flex-col sm:flex-row gap-5">
      <div className="relative w-40 h-40 shrink-0 rounded-md border border-ink-300/70 bg-ink-200 overflow-hidden flex items-center justify-center">
        {url ? <img src={url} alt={`${project.book_title || project.name}封面`} className="w-full h-full object-cover" />
          : <span className="text-sm text-ink-500">暂无封面</span>}
        {generating && <div className="absolute inset-x-0 bottom-0 bg-ink-100/95 p-2">
          <div className="h-2 rounded bg-ink-300 overflow-hidden"><div className="h-full bg-brand-500 transition-all" style={{ width: `${status.progress}%` }} /></div>
          <div className="text-xs text-ink-700 mt-1">生成中 · {status.progress}%</div>
        </div>}
      </div>
      <div className="space-y-3 min-w-0">
        <h3 className="font-semibold text-ink-800">书籍封面</h3>
        <p className="text-xs text-ink-500">支持 PNG、JPEG、WebP，最大 8 MB；上传或生成成功后保存到对象存储。</p>
        <div className="flex gap-2 flex-wrap">
          <input ref={fileRef} type="file" accept="image/png,image/jpeg,image/webp" className="hidden"
            onChange={e => upload(e.target.files?.[0])} />
          <button className="btn-ghost text-xs" disabled={busy || generating} onClick={() => fileRef.current?.click()}>上传自定义封面</button>
          <button className="btn-ghost text-xs" disabled={busy || generating} onClick={generate}>一键 AI 生成</button>
          {project.has_cover && <button className="btn-ghost text-xs" disabled={busy || generating} onClick={remove}>删除封面</button>}
        </div>
        {status.error && <p className="text-xs text-rose-400">{status.error}</p>}
      </div>
    </div>
  );
}

function OverviewTab({
  project,
  buildRunning,
  onTab,
  onReload,
}: {
  project: ProjectDetailResp;
  buildRunning: boolean;
  onTab: (t: Tab) => void;
  onReload: () => void;
}) {
  const [prepareTip, setPrepareTip] = useState<string | null>(null);
  const [cancelBusy, setCancelBusy] = useState(false);
  const [uploadBusy, setUploadBusy] = useState(false);
  const [uploadErr, setUploadErr] = useState<string | null>(null);
  const [dragOver, setDragOver] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const prog = project.prepare_progress;

  const needsImport = !project.source_filename;
  const needsPrepare = project.status === 'draft' || project.status === 'imported';

  const isPreparing = project.status === 'preparing';
  const hasPrepareError = Boolean(prog?.last_error);

  // 识别排队中：轮询队列，拿到本项目在识别车道的位置，支持取消排队
  const [queueSnap, setQueueSnap] = useState<QueueSnapshot | null>(null);
  useEffect(() => {
    if (project.status !== 'queued') { setQueueSnap(null); return; }
    let alive = true;
    const load = async () => {
      try {
        const d = await api.queueList();
        if (alive) setQueueSnap(d);
      } catch { /* ignore */ }
    };
    load();
    const id = setInterval(load, 5000);
    return () => { alive = false; clearInterval(id); };
  }, [project.status]);
  const myPrepareQueue = queueSnap?.items.find(
    i => i.kind === 'prepare' && i.project_id === project.project_id && i.status === 'queued',
  );

  // H-13：服务器时钟校准 + 每秒 tick —— 识别中正在执行的阶段耗时直观跳动；
  // ready 后（stage=done）各阶段耗时已写死，无需 tick
  const serverNowMs = useServerNow(prog?.server_now_ms, isPreparing);

  const failedCharSlicesN = prog?.char_failed_slices_n ?? 0;
  const failedDialogueBatchesN = prog?.dialogue_failed_batch_count ?? 0;
  const missingVoiceRecsN = prog?.voice_recs_missing_count ?? 0;
  // 润色纠错：3 次重试仍失败 → 该章静默保留原文，必须让用户看见
  const polishFailedN = prog?.polish_failed_n ?? 0;
  const polishTotalN = prog?.polish_total ?? 0;
  // H-26：422 审核拒绝章（输入含敏感词，重跑永远再被拒）≠ 可补跑失败，
  // 单独展示，避免用户误以为重跑能救回
  const polishContentRejectedN = prog?.polish_content_rejected_n ?? 0;
  const hasPartialFailures =
    failedCharSlicesN > 0 || failedDialogueBatchesN > 0 || polishFailedN > 0 || missingVoiceRecsN > 0;
  const hasContentRejected = polishContentRejectedN > 0;

  // 后端 tags 是逗号分隔字符串，展示前拆成数组（不能直接 .map）
  const tagList = splitTags(project.tags);
  const xt = project.ximalaya_tags;
  const ximalayaGroups: { label: string; values: string[] }[] = xt ? [
    { label: '内容分类', values: [xt.content_category || ''] },
    { label: '受众', values: [xt.audience || ''] },
    { label: '题材', values: [xt.genre || ''] },
    { label: '子类', values: [xt.sub_genre || ''] },
    { label: '情节', values: xt.plot || [] },
    { label: '恋爱', values: xt.love || [] },
    { label: '角色', values: xt.role || [] },
    { label: '风格', values: xt.style || [] },
    { label: '背景', values: xt.background || [] },
    { label: '自定义标签', values: xt.extra || [] },
  ].filter(group => group.values.some(Boolean)) : [];

  const handlePrepare = async () => {
    setPrepareTip(null);
    try {
      const res = await api.projectPrepare(project.project_id);
      if (res?.message) {
        setPrepareTip(res.message);
        setTimeout(() => setPrepareTip(null), 8000);
      }
      await onReload();
    } catch (e: any) {
      alert(`识别触发失败: ${e?.message || e}`);
    }
  };

  // 取消失败/排队中的识别（仅 queued 项）
  const handleCancelQueue = async () => {
    if (!myPrepareQueue) return;
    try {
      await api.queueCancel(myPrepareQueue.id);
      await onReload();
    } catch (e: any) {
      alert(`取消排队失败: ${e?.message || e}`);
    }
  };

  // 强制重新识别：对已识别完成的书也能重跑（清 checkpoint）。
  const handleReidentify = async (scope: 'dialogue' | 'all') => {
    const msg = scope === 'all'
      ? '全量重新识别：会重跑 切章→角色识别→对白归属→情绪/音色（耗时/费额度最大，保留历史音频）。\n确定继续？'
      : '重新识别：重跑「对白归属 + 情绪」（保留角色识别与润色，用于修复说话人判定/群众/省略号等问题）。\n确定继续？';
    if (!window.confirm(msg)) return;
    setPrepareTip(null);
    try {
      const res = await api.projectPrepare(project.project_id, { force: true, scope });
      if (res?.message) {
        setPrepareTip(res.message);
        setTimeout(() => setPrepareTip(null), 8000);
      }
      await onReload();
    } catch (e: any) {
      alert(`重新识别触发失败: ${e?.message || e}`);
    }
  };

  // H-2：取消正在运行的识别（不算失败；checkpoint 保留，可断点续跑）
  const handlePrepareCancel = async () => {
    if (!window.confirm('确定取消识别？已完成的部分会保留，之后可从断点继续。')) return;
    setCancelBusy(true);
    try {
      const res = await api.projectPrepareCancel(project.project_id);
      setPrepareTip(res.message || '已取消。');
      setTimeout(() => setPrepareTip(null), 8000);
      await onReload();
    } catch (e: any) {
      alert(`取消识别失败: ${e?.message || e}`);
    } finally {
      setCancelBusy(false);
    }
  };

  const handleUpload = async (file: File) => {
    setUploadBusy(true);
    setUploadErr(null);
    try {
      await api.projectImport(project.project_id, file);
      await onReload();
    } catch (e: any) {
      setUploadErr(String(e?.message || e));
    } finally {
      setUploadBusy(false);
    }
  };

  const chooseFile = (file: File) => {
    if (uploadBusy || isPreparing || buildRunning) return;
    if (project.source_filename && !window.confirm(
      '替换源文件会清除当前章节、角色和对白识别结果，需要重新识别；历史生成音频会保留。确定继续？'
    )) return;
    handleUpload(file);
  };

  const handleDrop = (e: React.DragEvent) => {
    e.preventDefault();
    setDragOver(false);
    const f = e.dataTransfer.files?.[0];
    if (f) chooseFile(f);
  };

  return (
    <div className="space-y-4">
      <input
        ref={fileInputRef}
        type="file"
        accept=".txt,.md,.epub"
        onChange={e => { const f = e.target.files?.[0]; e.currentTarget.value = ''; if (f) chooseFile(f); }}
        className="hidden"
      />
      {prepareTip && (
        <div className="rounded-lg px-4 py-3 text-sm flex items-center gap-2"
          style={{
            border: '1px solid rgba(var(--brand-500), 0.35)',
            background: 'rgba(var(--brand-500), 0.10)',
            color: 'rgb(var(--brand-200))',
          }}>
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M12 22c5.523 0 10-4.477 10-10S17.523 2 12 2 2 6.477 2 12s4.477 10 10 10z"/><path d="m9 12 2 2 4-4"/></svg>
          {prepareTip}
        </div>
      )}

      {project.source_filename && !isPreparing && (
        <div className="glass-panel flex items-center justify-between gap-3 flex-wrap">
          <div className="min-w-0">
            <div className="text-sm text-ink-700 truncate">源文件：{project.source_filename}</div>
            <div className="text-xs text-ink-500 mt-1">{buildRunning
              ? '合成运行中，请先取消构建再替换源文件。'
              : '替换后需重新识别；历史生成音频会保留。'}</div>
          </div>
          <button type="button" className="btn-ghost text-xs !py-1.5" disabled={uploadBusy || buildRunning}
            onClick={() => fileInputRef.current?.click()}>
            {uploadBusy ? '导入中…' : '替换源文件'}
          </button>
          {uploadErr && <div className="w-full text-xs text-rose-300">{uploadErr}</div>}
        </div>
      )}

      {/* ===== 上传区（draft 且无文件时）===== */}
      {needsImport && !isPreparing && (
        <div
          onDragOver={e => { e.preventDefault(); setDragOver(true); }}
          onDragLeave={() => setDragOver(false)}
          onDrop={handleDrop}
          onClick={() => !uploadBusy && fileInputRef.current?.click()}
          className={`rounded-lg border-2 border-dashed transition-all text-center py-10 px-4 cursor-pointer ${
            dragOver
              ? 'border-brand-400 bg-brand-500/10'
              : 'border-ink-300/70 hover:border-ink-400 hover:bg-ink-200'
          }`}
        >
          {uploadBusy ? (
            <div>
              <div className="inline-block w-8 h-8 border-2 border-brand-500/30 border-t-brand-500 rounded-full animate-spin mb-3" />
              <div className="text-sm text-ink-600">导入中…</div>
            </div>
          ) : (
            <div>
              <div className="mx-auto mb-3 w-12 h-12 rounded-lg grid place-items-center bg-ink-200 border border-ink-300 text-ink-500">
                <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"><path d="M4 19.5v-15A2.5 2.5 0 0 1 6.5 2H20v20H6.5a2.5 2.5 0 0 1 0-5H20"/></svg>
              </div>
              <div className="text-sm text-ink-600 font-medium">拖拽文件到这里，或点击选择</div>
              <div className="text-xs text-ink-500 mt-2">支持 TXT、Markdown、EPUB 格式</div>
            </div>
          )}
          {uploadErr && (
            <div className="mt-3 text-xs text-rose-300 bg-rose-500/10 rounded-lg px-3 py-2 inline-block">
              {uploadErr}
            </div>
          )}
        </div>
      )}

      {/* ===== 识别失败 Banner ===== */}
      {hasPrepareError && (
        <div className="glass-panel border-red-500/40 !bg-red-500/5 space-y-3">
          <div className="flex items-start justify-between gap-3 flex-wrap">
            <div className="min-w-0 flex items-start gap-2">
              <div className="w-9 h-9 rounded-md grid place-items-center bg-red-500/20 text-red-300 shrink-0">
                <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>
              </div>
              <div className="min-w-0">
                <div className="font-semibold text-red-200 mb-1">识别失败</div>
                <div className="text-sm text-red-200/90 break-words whitespace-pre-wrap">
                  {prog!.last_error}
                </div>
                {prog!.last_error_at && (
                  <div className="text-[11px] text-ink-500 mt-1 tabular-nums">
                    时间: {prog!.last_error_at}
                    {prog!.last_error_type && ` · 类型: ${prog!.last_error_type}`}
                  </div>
                )}
              </div>
            </div>
            <div className="flex items-center gap-2 shrink-0">
              <button className="btn-ghost text-xs !py-1.5" onClick={() => onReload()}>刷新</button>
              <button className="btn-danger !py-1.5 !px-3 text-xs" onClick={handlePrepare}>
                <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round"><path d="M3 12a9 9 0 0 1 15-6.7L21 8"/><path d="M21 3v5h-5"/><path d="M21 12a9 9 0 0 1-15 6.7L3 16"/><path d="M3 21v-5h5"/></svg>
                重新识别
              </button>
            </div>
          </div>
          {prog?.prev_error?.msg && (
            <details className="text-[11px] text-ink-500">
              <summary className="cursor-pointer select-none">上次失败记录</summary>
              <div className="mt-1 whitespace-pre-wrap break-words">
                {prog.prev_error.at && `${prog.prev_error.at}  `}
                {prog.prev_error.msg}
              </div>
            </details>
          )}
        </div>
      )}

      {/* ===== 识别中：7阶段时间线 ===== */}
      {isPreparing && (
        <div className="glass-panel space-y-4 relative overflow-hidden">
          <div className="flex items-center justify-between gap-3 flex-wrap relative">
            <div className="min-w-0 flex-1">
              {/* H-13b：标题与时间线一致用推断阶段（split/polish 期间 stage 停在 start） */}
              <div className="font-semibold text-ink-800 truncate">
                {stageLabel(inferRunningStage(prog) ?? prog?.stage)}
              </div>
              {prog?.updated_at && (
                <div className="text-[11px] text-ink-500 tabular-nums mt-0.5">
                  更新于 {relativeTime(prog.updated_at)}
                </div>
              )}
            </div>
            <div className="flex items-center gap-2 shrink-0">
              <button className="btn-ghost text-xs !py-1.5" onClick={() => onReload()}>刷新</button>
              <button className="btn-ghost text-xs !py-1.5" onClick={handlePrepare}>
                <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round"><path d="M3 12a9 9 0 0 1 15-6.7L21 8"/><path d="M21 3v5h-5"/><path d="M21 12a9 9 0 0 1-15 6.7L3 16"/><path d="M3 21v-5h5"/></svg>
                重跑
              </button>
              {/* H-2：取消识别（不算失败，checkpoint 保留可续跑） */}
              <button className="btn-danger !py-1.5 !px-3 text-xs" onClick={handlePrepareCancel} disabled={cancelBusy}>
                <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round"><rect x="6" y="6" width="12" height="12" rx="2"/></svg>
                {cancelBusy ? '取消中…' : '取消识别'}
              </button>
            </div>
          </div>

          {/* 7阶段时间线 */}
          <div className="relative">
            <PipelineTimeline prog={prog} serverNowMs={serverNowMs} />
          </div>

          {/* H-25 方案一：角色识别来源透出 —— 名单聚合时「角色识别」步骤几乎秒过，
              不解释的话用户会疑惑步骤是否真的跑了 */}
          {prog?.char_source && prog.char_source !== 'full_scan' && (
            <div className="text-[11px] text-ink-600 flex items-center gap-1.5 flex-wrap">
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" className="shrink-0 text-emerald-300"><path d="M13 2 3 14h9l-1 8 10-12h-9l1-8z"/></svg>
              {prog.char_source === 'polish_mentions' ? (
                <span>
                  角色识别复用润色的人物提及名单（覆盖 {prog.char_mention_covered_n ?? 0}/{project.chapter_count} 章），
                  直接聚合生成档案，无需重读全文
                </span>
              ) : (
                <span>
                  角色识别：润色名单覆盖 {prog.char_mention_covered_n ?? 0}/{project.chapter_count} 章，
                  其余 {Math.max(0, project.chapter_count - (prog.char_mention_covered_n ?? 0))} 章回退切片扫描
                </span>
              )}
            </div>
          )}

          {/* H-3：LLM 调用量/耗时估算（prepare 开始后即有） */}
          {prog?.llm_estimate && (
            <div className="text-[11px] text-ink-500 tabular-nums flex flex-wrap items-center gap-x-3">
              <span>
                预计 LLM 调用 <span className="text-ink-600 font-medium">{prog.llm_estimate.total_calls}</span> 次
                （角色 {prog.llm_estimate.char_calls} · 对白 {prog.llm_estimate.dialogue_calls} · 指令 {prog.llm_estimate.instruction_calls}
                {prog.llm_estimate.polish_calls > 0 ? ` · 润色 ${prog.llm_estimate.polish_calls}` : ''}）
              </span>
              <span>
                {prog.llm_estimate.est_hours >= 1
                  ? `约 ${prog.llm_estimate.est_hours.toFixed(1)} 小时`
                  : `约 ${Math.max(1, Math.round(prog.llm_estimate.est_hours * 60))} 分钟`}
                （并发 {prog.llm_estimate.concurrency} · {(prog.llm_estimate.total_chars / 10000).toFixed(1)} 万字）
              </span>
            </div>
          )}

          {hasPartialFailures && !hasPrepareError && (
            <div className="rounded-lg border border-orange-500/30 bg-orange-500/10 px-3 py-2 text-xs text-orange-200 flex items-center gap-1.5">
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" className="shrink-0"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>
              <span>部分切片/批失败，将在重跑识别时自动补跑：</span>
              {failedCharSlicesN > 0 && <span className="ml-2">角色切片失败 {failedCharSlicesN} 个</span>}
              {failedCharSlicesN > 0 && failedDialogueBatchesN > 0 && '，'}
              {failedDialogueBatchesN > 0 && <span className="ml-2">对白批失败 {failedDialogueBatchesN} 个</span>}
              {(failedCharSlicesN > 0 || failedDialogueBatchesN > 0) && polishFailedN > 0 && '，'}
              {polishFailedN > 0 && (
                <span className="ml-2">
                  润色纠错失败 {polishFailedN}/{polishTotalN} 章（已保留原文）
                </span>
              )}
            </div>
          )}

          {/* H-26：审核拒绝章（422）单独提示——重跑不会自动补跑，避免用户误期待 */}
          {hasContentRejected && !hasPrepareError && (
            <div className="rounded-lg border border-ink-400/40 bg-ink-500/10 px-3 py-2 text-xs text-ink-300 flex items-start gap-1.5">
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" className="shrink-0 mt-0.5"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>
              <span>
                {polishContentRejectedN} 章因内容审核被 LLM 拒绝（{polishContentRejectedN}/{polishTotalN}，已保留原文）。这些章重跑识别也不会重试——如需润色请更换 LLM 渠道后重新导入源文件。
              </span>
            </div>
          )}
        </div>
      )}

      {/* ===== 识别排队中（识别车道串行，前面任务完成后自动开始）===== */}
      {project.status === 'queued' && (
        <div className="glass-panel !border-brand-500/40 !bg-brand-500/[0.06]">
          <div className="flex items-center justify-between gap-3 flex-wrap">
            <div className="flex items-start gap-3 min-w-0 flex-1">
              <div className="w-10 h-10 rounded-md grid place-items-center bg-brand-500/20 text-brand-300 shrink-0">
                <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><line x1="3" y1="6" x2="3.01" y2="6"/><line x1="3" y1="12" x2="3.01" y2="12"/><line x1="3" y1="18" x2="3.01" y2="18"/></svg>
              </div>
              <div className="min-w-0">
                <div className="font-semibold text-ink-800 mb-0.5">已加入识别队列</div>
                <div className="text-sm text-ink-600">
                  {myPrepareQueue
                    ? <>前面还有 <b>{Math.max(0, myPrepareQueue.position - 1)}</b> 个识别任务，前面的任务完成后会自动开始。</>
                    : '正在排队，前面的识别任务完成后会自动开始。'}
                </div>
              </div>
            </div>
            {myPrepareQueue && (
              <button className="btn-ghost shrink-0 text-xs" onClick={handleCancelQueue}>
                取消排队
              </button>
            )}
          </div>
        </div>
      )}

      {/* ===== H-2：已取消 Banner（stage=cancelled，非失败；断点保留可续跑）===== */}
      {prog?.stage === 'cancelled' && !isPreparing && (
        <div className="glass-panel !border-ink-400/50 !bg-ink-500/[0.06]">
          <div className="flex items-center justify-between gap-3 flex-wrap">
            <div className="flex items-start gap-3 min-w-0 flex-1">
              <div className="w-10 h-10 rounded-md grid place-items-center bg-ink-500/20 text-ink-500 shrink-0">
                <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><circle cx="12" cy="12" r="10"/><line x1="8" y1="12" x2="16" y2="12"/></svg>
              </div>
              <div className="min-w-0">
                <div className="font-semibold text-ink-800 mb-0.5">识别已取消</div>
                <div className="text-sm text-ink-600">
                  已完成的阶段会保留{prog.cancelled_at && `（取消于 ${prog.cancelled_at}）`}，重新识别时将从断点继续，不会重跑已完成的部分。
                </div>
              </div>
            </div>
            <button className="btn-primary shrink-0" onClick={handlePrepare}>
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><polygon points="5 3 19 12 5 21 5 3"/></svg>
              从断点继续
            </button>
          </div>
        </div>
      )}

      {/* ===== 已导入但未识别 Banner（取消后由上面的取消 Banner 接管）===== */}
      {needsPrepare && !isPreparing && project.source_filename && prog?.stage !== 'cancelled' && (
        <div className="glass-panel !border-brand-500/40 !bg-brand-500/[0.06] relative overflow-hidden">
          <div className="flex items-center justify-between gap-3 flex-wrap relative">
            <div className="flex items-start gap-3 min-w-0 flex-1">
              <div className="w-10 h-10 rounded-md grid place-items-center bg-brand-500/20 text-brand-300 shrink-0">
                <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>
              </div>
              <div className="min-w-0">
                <div className="font-semibold text-ink-800 mb-0.5">已就绪，开始识别</div>
                <div className="text-sm text-ink-600">
                  已上传文件「{project.source_filename}」，点击开始识别章节、角色与对白归属。
                </div>
              </div>
            </div>
            <button className="btn-primary shrink-0" onClick={handlePrepare}>
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>
              开始识别
            </button>
          </div>
        </div>
      )}

      {/* 已识别完成：强制重新识别（应用最新说话人判定/群众/省略号等修复） */}
      {(project.status === 'ready' || project.status === 'partial_success') && !isPreparing && (
        <div className="glass-panel !border-brand-500/30 !bg-brand-500/[0.04]">
          <div className="flex items-center justify-between gap-3 flex-wrap">
            <div className="text-sm">
              <span className="font-semibold text-ink-800">已识别完成。</span>{' '}
              <span className="text-ink-600">
                想应用最新的说话人判定/群众/省略号等修复？可强制重新识别：默认只重跑「对白归属 + 情绪」（保留角色识别与润色，较省时），或全量重做。
              </span>
            </div>
            <div className="flex items-center gap-2 shrink-0">
              <button className="btn-primary text-xs !py-1.5" onClick={() => handleReidentify('dialogue')}>
                重新识别（重跑对白+情绪）
              </button>
              <button className="btn-ghost text-xs !py-1.5" onClick={() => handleReidentify('all')}>
                全量重识别
              </button>
            </div>
          </div>
        </div>
      )}

      {(project.status === 'ready' || project.status === 'partial_success') && hasPartialFailures && !isPreparing && (
        <div className="glass-panel !border-orange-500/30 !bg-orange-500/[0.05]">
          <div className="flex items-center justify-between gap-3 flex-wrap">
            <div className="text-sm">
              <span className="font-semibold text-ink-800">可补跑失败部分：</span>{' '}
              <span className="text-ink-600">
                {failedCharSlicesN > 0 && <>角色识别失败切片 {failedCharSlicesN} 个</>}
                {failedCharSlicesN > 0 && failedDialogueBatchesN > 0 && '，'}
                {failedDialogueBatchesN > 0 && <>对白归属失败批 {failedDialogueBatchesN} 个</>}
                {(failedCharSlicesN > 0 || failedDialogueBatchesN > 0) && polishFailedN > 0 && '，'}
                {polishFailedN > 0 && <>润色纠错失败 {polishFailedN}/{polishTotalN} 章</>}
                {(failedCharSlicesN > 0 || failedDialogueBatchesN > 0 || polishFailedN > 0) && missingVoiceRecsN > 0 && '，'}
                {missingVoiceRecsN > 0 && <>缺少音色推荐 {missingVoiceRecsN} 人</>}
              </span>
            </div>
            <button className="btn-ghost text-xs !py-1.5" onClick={handlePrepare}>
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round"><path d="M3 12a9 9 0 0 1 15-6.7L21 8"/><path d="M21 3v5h-5"/><path d="M21 12a9 9 0 0 1-15 6.7L3 16"/><path d="M3 21v-5h5"/></svg>
              重新识别（自动补跑失败部分）
            </button>
          </div>
        </div>
      )}

      {/* H-26：审核拒绝章（422）在 ready 态也要单独说明，不混进「可补跑」 */}
      {(project.status === 'ready' || project.status === 'partial_success') && hasContentRejected && !isPreparing && (
        <div className="glass-panel !border-ink-400/40 !bg-ink-500/[0.04]">
          <div className="text-sm flex items-start gap-2">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" className="shrink-0 mt-0.5 text-ink-500"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>
            <span className="text-ink-600">
              <span className="font-semibold text-ink-800">
                内容审核拒绝 {polishContentRejectedN}/{polishTotalN} 章
                {prog?.polish_content_rejected_chapters?.length ? `（第 ${prog.polish_content_rejected_chapters.slice(0, 8).join('、')}${polishContentRejectedN > 8 ? ' 等' : ''} 章）` : ''}
                ：{' '}
              </span>
              这些章被 LLM 内容审核拦截、已保留原文，重跑识别不会重试（同样的文本会再次被拒）。如需润色这些章，请更换 LLM 渠道后重新导入源文件。
            </span>
          </div>
        </div>
      )}

      {/* H-13：识别完成后各阶段耗时汇总（热点定位：一眼看出时间花在哪） */}
      {(project.status === 'ready' || project.status === 'partial_success') && !isPreparing && prog?.stage_timings && (
        <div className="glass-panel">
          <div className="text-xs text-ink-500 flex flex-wrap items-center gap-x-3 gap-y-1">
            <span className="font-medium text-ink-600 shrink-0">识别耗时：</span>
            {PIPELINE_STAGES
              .filter(st => typeof prog.stage_timings?.[st.key]?.elapsed_ms === 'number')
              .map(st => (
                <span key={st.key} className="tabular-nums">
                  {st.label} <span className="text-ink-600 font-medium">{fmtElapsed(prog.stage_timings![st.key]!.elapsed_ms)}</span>
                </span>
              ))}
            {/* H-25：本次角色识别的来源（名单聚合 vs 切片扫描） */}
            {prog?.char_source && prog.char_source !== 'full_scan' && (
              <span className="text-emerald-300/90">
                · 角色来自{prog.char_source === 'polish_mentions' ? '润色名单聚合' : '润色名单 + 切片扫描'}
                {prog.char_mention_covered_n ? `（名单覆盖 ${prog.char_mention_covered_n} 章）` : ''}
              </span>
            )}
          </div>
        </div>
      )}

      {/* 概览 4 卡 */}
      <div className="grid sm:grid-cols-2 lg:grid-cols-4 gap-3 sm:gap-4">
        <OverviewStat label="章节数" value={String(project.chapter_count)}
          icon={<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M4 19.5v-15A2.5 2.5 0 0 1 6.5 2H20v20H6.5a2.5 2.5 0 0 1 0-5H20"/></svg>}
          color="rgb(var(--brand-400))" />
        <OverviewStat label="角色数" value={String(project.characters.length)}
          icon={<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>}
          color="rgb(var(--palette-purple-fg))" />
        <OverviewStat label="文件大小" value={formatSize(project.source_file_size)}
          icon={<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M14.5 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7.5L14.5 2z"/><polyline points="14 2 14 8 20 8"/></svg>}
          color="rgb(var(--status-info-fg))" />
        <OverviewStat label="创建时间" value={project.created_at ? parseTime(project.created_at).toLocaleDateString('zh-CN') : '—'}
          icon={<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><rect x="3" y="4" width="18" height="18" rx="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/></svg>}
          color="rgb(var(--ink-600))" />
      </div>

      <CoverPanel project={project} onReload={onReload} />

      {(project.description || project.book_category || project.selling_points || tagList.length > 0) && (
        <div className="glass-panel space-y-3">
          {project.book_category && <div><span className="text-xs text-ink-500 mr-2">书籍分类</span><span className="text-sm text-ink-700">{project.book_category}</span></div>}
          {project.selling_points && <div><div className="text-xs text-ink-500 mb-1">卖点</div><div className="text-sm text-ink-700">{project.selling_points}</div></div>}
          {project.description && (
            <div>
              <div className="text-xs text-ink-500 mb-1 tracking-wider uppercase">介绍</div>
              <div className="text-sm text-ink-700 leading-relaxed whitespace-pre-wrap">{project.description.slice(0, 150)}{project.description.length > 150 && <details className="inline"><summary className="inline cursor-pointer text-brand-400">…展开全文</summary><span className="block whitespace-pre-wrap mt-2">{project.description.slice(150)}</span></details>}</div>
            </div>
          )}
          {tagList.length > 0 && (
            <div className="flex items-center gap-2 flex-wrap">
              <span className="text-xs text-ink-500">标签</span>
              {tagList.map((t, i) => (
                <span key={i} className="chip-soft">#{t}</span>
              ))}
            </div>
          )}
        </div>
      )}

      {ximalayaGroups.length > 0 && (
        <div className="glass-panel space-y-3">
          <div className="flex items-center justify-between gap-3">
            <h3 className="font-semibold text-ink-800 flex items-center gap-2">
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M20.59 13.41 13.42 20.6a2 2 0 0 1-2.83 0L2 12V2h10l8.59 8.59a2 2 0 0 1 0 2.82z"/><circle cx="7" cy="7" r="1.5"/></svg>
              喜马拉雅专辑标签
            </h3>
            <span className="text-[11px] text-ink-500">识别时自动匹配，可在设置页重新生成</span>
          </div>
          <div className="grid gap-2 sm:grid-cols-2">
            {ximalayaGroups.map(group => (
              <div key={group.label} className="flex items-start gap-2 min-w-0">
                <span className="text-xs text-ink-500 w-20 shrink-0 pt-0.5">{group.label}</span>
                <div className="flex flex-wrap gap-1.5 min-w-0">
                  {group.values.filter(Boolean).map((value, i) => (
                    <span key={`${group.label}-${i}-${value}`} className="chip-soft">{value}</span>
                  ))}
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      <div className="glass-panel space-y-3">
        <div className="flex items-center justify-between">
          <h3 className="font-semibold text-ink-800 flex items-center gap-2">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/></svg>
            最近一次构建
          </h3>
          <button className="btn-ghost !py-1.5 text-xs" onClick={() => onTab('builds')}>
            查看全部
            <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round"><path d="m9 18 6-6-6-6"/></svg>
          </button>
        </div>
        {project.last_build ? (
          <LastBuildSummary
            build={project.last_build}
            onGotoBuilds={() => onTab('builds')}
          />
        ) : (
          <div className="text-sm text-ink-500">
            还没有构建记录，到「构建」Tab 启动第一次生成。
          </div>
        )}
      </div>

      <div className="grid sm:grid-cols-3 gap-3">
        {[
          { key: 'chapters' as Tab, title: '查看章节', sub: `共 ${project.chapter_count} 章 · 试听下载`, icon: <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M4 19.5v-15A2.5 2.5 0 0 1 6.5 2H20v20H6.5a2.5 2.5 0 0 1 0-5H20"/></svg>, color: 'rgb(var(--brand-500))' },
          { key: 'voices' as Tab, title: '配置音色', sub: `${project.characters.length} 个角色 · 旁白与语速`, icon: <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2"/></svg>, color: 'rgb(var(--status-error-bg))' },
          { key: 'settings' as Tab, title: '项目设置', sub: '名称 · 描述 · 标签 · 默认配置', icon: <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><circle cx="12" cy="12" r="3"/><path d="M12 1v6m0 10v6m11-11h-6M7 12H1m15.5-7.5-4.2 4.2M11.7 12.3 7.5 16.5m0-9 4.2 4.2m4.8 4.8 4.2 4.2"/></svg>, color: 'rgb(var(--status-info-bg))' },
        ].map(it => (
          <button
            key={it.key}
            onClick={() => onTab(it.key)}
            className="glass-panel text-left !p-4 flex items-start gap-3 hover:!border-brand-500/40 transition-all group"
          >
            <div
              className="w-10 h-10 rounded-md grid place-items-center shrink-0 transition-all group-hover:scale-105"
              style={{
                background: `linear-gradient(135deg, ${it.color}33 0%, ${it.color}11 100%)`,
                border: `1px solid ${it.color}55`,
                color: it.color,
              }}
            >
              {it.icon}
            </div>
            <div className="min-w-0 flex-1">
              <div className="text-sm font-semibold text-ink-800">{it.title}</div>
              <div className="text-xs text-ink-500 mt-0.5">{it.sub}</div>
            </div>
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" className="text-ink-500 shrink-0 group-hover:translate-x-0.5 group-hover:text-brand-400 transition-all"><path d="m9 18 6-6-6-6"/></svg>
          </button>
        ))}
      </div>
    </div>
  );
}

function OverviewStat({
  label, value, icon, color,
}: { label: string; value: string; icon: JSX.Element; color: string }) {
  return (
    <div className="glass-panel !p-4">
      <div className="flex items-center justify-between">
        <span className="text-xs text-ink-500 tracking-wide">{label}</span>
        <span className="grid place-items-center w-7 h-7 rounded-md" style={{ color }}>
          {icon}
        </span>
      </div>
      <div className="text-2xl sm:text-[26px] font-bold tracking-tight mt-2 truncate text-ink-900 tabular-nums">
        {value}
      </div>
    </div>
  );
}

function LastBuildSummary({
  build,
  onGotoBuilds,
}: {
  build: NonNullable<ProjectDetailResp['last_build']>;
  onGotoBuilds: () => void;
}) {
  const pct =
    build.total_chapters > 0
      ? Math.round((build.completed_chapters / build.total_chapters) * 100)
      : 0;
  return (
    <div className="space-y-2.5">
      <div className="flex items-center gap-3 flex-wrap">
        <StatusBadge status={build.status} />
        <span className="text-sm text-ink-600 tabular-nums">
          {build.completed_chapters} / {build.total_chapters} 章 · {pct}%
        </span>
        <span className="text-xs text-ink-500 ml-auto tabular-nums">
          {relativeTime(build.created_at)}
        </span>
      </div>
      <div className="progress-track">
        <div
          className="h-full rounded-full transition-all duration-500"
          style={{
            width: `${pct}%`,
            backgroundColor:
              BUILD_DONE_STATES.includes(build.status)
                ? 'rgb(var(--status-ready-bg))'
                : build.status === 'failed'
                ? 'rgb(var(--status-error-bg))'
                : isBuildRunning(build.status)
                ? 'rgb(var(--status-warn-bg))'
                : 'rgb(var(--brand-500))',
          }}
        />
      </div>
      <button className="btn-ghost !py-1 text-xs" onClick={onGotoBuilds}>
        查看构建详情
        <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round"><path d="m9 18 6-6-6-6"/></svg>
      </button>
    </div>
  );
}

// =================== Chapters Tab ===================
// =================== 角色颜色工具 ===================

// 情感预设（MiniMax 官方 emotion 枚举为主；豆包 TTS 2.0 兼容同名值）
const EMOTION_PRESETS = [
  { value: '', label: '默认' },
  { value: 'calm', label: '平静' },
  { value: 'happy', label: '开心' },
  { value: 'sad', label: '悲伤' },
  { value: 'angry', label: '愤怒' },
  { value: 'surprised', label: '惊讶' },
  { value: 'fearful', label: '恐惧' },
  { value: 'gentle', label: '温柔' },
  { value: 'cold', label: '冷漠' },
];
// Build 级运行态判定：后端 Build.status ∈ {queued, running, success, partial_success, failed, cancelled}
// （'synthesizing'/'preparing' 是项目级响应层映射，不用于 build 判断）
const BUILD_RUNNING_STATES = ['queued', 'running', 'synthesizing', 'preparing'];
const BUILD_DONE_STATES = ['done', 'success', 'partial_success'];
function isBuildRunning(status: string): boolean {
  return BUILD_RUNNING_STATES.includes(status);
}
const CHARACTER_COLORS: { bg: string; fg: string; border: string }[] = [
  { bg: 'rgba(var(--palette-purple-bg), 0.14)', fg: 'rgb(var(--palette-purple-fg))', border: 'rgba(var(--palette-purple-bg), 0.30)' },   // 紫
  { bg: 'rgba(var(--palette-pink-bg), 0.14)',   fg: 'rgb(var(--palette-pink-fg))',   border: 'rgba(var(--palette-pink-bg), 0.30)' },    // 粉
  { bg: 'rgba(var(--palette-cyan-bg), 0.14)',   fg: 'rgb(var(--palette-cyan-fg))',   border: 'rgba(var(--palette-cyan-bg), 0.30)' },    // 青
  { bg: 'rgba(var(--palette-green-bg), 0.14)',  fg: 'rgb(var(--palette-green-fg))',  border: 'rgba(var(--palette-green-bg), 0.30)' },   // 绿
  { bg: 'rgba(var(--palette-yellow-bg), 0.14)', fg: 'rgb(var(--palette-yellow-fg))', border: 'rgba(var(--palette-yellow-bg), 0.30)' },  // 黄
  { bg: 'rgba(var(--palette-blue-bg), 0.14)',   fg: 'rgb(var(--palette-blue-fg))',   border: 'rgba(var(--palette-blue-bg), 0.30)' },    // 蓝
  { bg: 'rgba(var(--palette-rose-bg), 0.14)',   fg: 'rgb(var(--palette-rose-fg))',   border: 'rgba(var(--palette-rose-bg), 0.30)' },    // 红
  { bg: 'rgba(var(--palette-mint-bg), 0.14)',   fg: 'rgb(var(--palette-mint-fg))',   border: 'rgba(var(--palette-mint-bg), 0.30)' },    // 薄荷
];

function charColor(name: string): typeof CHARACTER_COLORS[number] {
  let h = 0;
  for (let i = 0; i < name.length; i++) h = (h * 31 + name.charCodeAt(i)) >>> 0;
  return CHARACTER_COLORS[h % CHARACTER_COLORS.length];
}

function Avatar({ name, size = 28 }: { name: string; size?: number }) {
  const c = charColor(name);
  const ch = name.trim()[0] || '?';
  return (
    <div
      className="shrink-0 grid place-items-center rounded-full text-xs font-bold select-none"
      style={{
        width: size, height: size,
        background: c.bg,
        color: c.fg,
        border: `1px solid ${c.border}`,
      }}
    >
      {ch}
    </div>
  );
}

// =================== Chapters Tab ===================
function ChaptersTab({ project }: { project: ProjectDetailResp }) {
  const chapters: ChapterSummary[] = project.chapters;
  const characters = project.characters || [];

  // 展开的章节 idx
  const [expandedIdx, setExpandedIdx] = useState<number | null>(null);
  const [chapterDetail, setChapterDetail] = useState<ChapterDetail | null>(null);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [visibleCount, setVisibleCount] = useState(CHAPTERS_PAGE_SIZE);

  // 低置信度对白数（待人工确认）
  const lowConfidenceN = useMemo(
    () => (chapterDetail?.dialogues || []).filter(d => d.confidence < 0.7).length,
    [chapterDetail]
  );

  // 逐行修正说话人：保存后本地同步（confidence 置 1.0，高亮消失）
  const onFixSpeaker = async (dlgId: number, speaker: string) => {
    try {
      const updated = await api.projectUpdateDialogueSpeaker(project.project_id, dlgId, speaker);
      setChapterDetail(prev =>
        prev
          ? { ...prev, dialogues: prev.dialogues.map(d => (d.id === dlgId ? updated : d)) }
          : prev
      );
    } catch (e: any) {
      alert(`修正说话人失败: ${e?.message || e}`);
    }
  };

  // 展开章节 → 拉取详情
  useEffect(() => {
    if (expandedIdx === null) { setChapterDetail(null); return; }
    let cancelled = false;
    setLoadingDetail(true);
    api.projectChapterDetail(project.project_id, expandedIdx)
      .then(d => { if (!cancelled) setChapterDetail(d); })
      .catch(err => { console.error('load chapter detail:', errToLog(err)); if (!cancelled) setChapterDetail(null); })
      .finally(() => { if (!cancelled) setLoadingDetail(false); });
    return () => { cancelled = true; };
  }, [expandedIdx, project.project_id]);

  // 展开：逐行文本标注中正在修正说话人的行 key
  const [editingLineKey, setEditingLineKey] = useState<number | null>(null);

  const onExpand = (idx: number) => {
    setExpandedIdx(prev => (prev === idx ? null : idx));
    setEditingLineKey(null);
  };

  // 把 chapter.text 按行拆成「普通文本 + 对白片段」。
  // 关键：高亮只包住真正属于对白的 anchor 部分，而不是整行；
  // 同一行有多句对白时也会按 anchor 切成多个高亮片段。
  type LineSegment = { text: string; dlg: DialogueLine | null };
  type ChapterLine = {
    key: number;
    text: string;
    speaker: string | null;
    dlg: DialogueLine | null;
    segments: LineSegment[];
  };
  const lines = useMemo<ChapterLine[]>(() => {
    if (!chapterDetail) return [];
    const raw = chapterDetail.text.split('\n').map(s => s.trimEnd());
    return raw.map((line, i) => {
      if (!line.trim()) {
        return { key: i, text: line, speaker: null, dlg: null, segments: [{ text: line, dlg: null }] };
      }
      type Match = { start: number; end: number; dlg: DialogueLine };
      const matches: Match[] = [];
      for (const d of chapterDetail.dialogues || []) {
        if (!d.speaker || d.speaker === '旁白' || d.speaker === 'narrator') continue;
        const anchors = [d.anchor_text, d.text].filter((a): a is string => Boolean(a && a.trim()));
        let best: { start: number; end: number } | null = null;
        for (const anchor of anchors) {
          const exact = anchor.trim();
          let start = line.indexOf(exact);
          let length = exact.length;
          // 某些模型拆行后 anchor 可能比当前行更长；只匹配行内真实内容。
          if (start < 0 && anchor.includes(line.trim())) {
            start = line.indexOf(line.trim());
            length = line.trim().length;
          }
          if (start >= 0 && length > 0) {
            if (!best || length > best.end - best.start) best = { start, end: start + length };
          }
        }
        if (best) matches.push({ ...best, dlg: d });
      }
      // 先按起点排序，重叠时保留更长的片段（避免同一段被多个对白重复标记）。
      matches.sort((a, b) => a.start - b.start || (b.end - b.start) - (a.end - a.start));
      const selected: Match[] = [];
      for (const m of matches) {
        if (m.end <= m.start) continue;
        if (selected.some(s => m.start < s.end && m.end > s.start)) continue;
        selected.push(m);
      }
      selected.sort((a, b) => a.start - b.start);
      const segments: LineSegment[] = [];
      let cursor = 0;
      for (const m of selected) {
        if (m.start > cursor) segments.push({ text: line.slice(cursor, m.start), dlg: null });
        segments.push({ text: line.slice(m.start, m.end), dlg: m.dlg });
        cursor = m.end;
      }
      if (cursor < line.length) segments.push({ text: line.slice(cursor), dlg: null });
      if (segments.length === 0) segments.push({ text: line, dlg: null });
      const primary = selected[0]?.dlg || null;
      return { key: i, text: line, speaker: primary?.speaker || null, dlg: primary, segments };
    });
  }, [chapterDetail]);

  // 角色（有对话的）：同一行可能包含多个角色，全部收集
  const usedSpeakers = useMemo(() => {
    const set = new Set<string>();
    for (const l of lines) {
      for (const seg of l.segments) {
        if (seg.dlg?.speaker) set.add(seg.dlg.speaker);
      }
    }
    return Array.from(set);
  }, [lines]);

  if (chapters.length === 0) {
    return (
      <div className="glass-panel text-center py-16 text-ink-500">
        <div className="mx-auto mb-3 w-14 h-14 rounded-lg grid place-items-center bg-ink-200 border border-ink-300 text-ink-500">
          <svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round"><polyline points="22 12 16 12 14 15 10 15 8 12 2 12"/><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/></svg>
        </div>
        <div className="text-sm font-medium text-ink-700">还没有章节</div>
        <div className="text-xs text-ink-500 mt-1">请先到「概览」触发识别</div>
      </div>
    );
  }

  return (
    <div className="space-y-4">
      {/* 章节列表面板 */}
      <div className="glass-panel space-y-3">
        <div className="flex items-center justify-between flex-wrap gap-2">
          <h3 className="font-semibold text-ink-800 flex items-center gap-2">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" className="text-brand-400"><path d="M4 19.5v-15A2.5 2.5 0 0 1 6.5 2H20v20H6.5a2.5 2.5 0 0 1 0-5H20"/></svg>
            章节
            <span className="text-sm text-ink-500 font-normal">{chapters.length} 章</span>
          </h3>
          <span className="chip-soft">阅读模式 · 音频播放与下载请到「构建」页</span>
        </div>

        <div className="space-y-2 max-h-[420px] overflow-y-auto pr-1">
          {chapters.slice(0, visibleCount).map(c => {
            const isOpen = expandedIdx === c.idx;
            return (
              <div key={c.idx} className="rounded-lg border bg-ink-200 border-ink-300/70 overflow-hidden transition-all duration-200">
                {/* 章首行（始终可见） */}
                <button
                  onClick={() => onExpand(c.idx)}
                  className="w-full p-3 text-left flex items-center gap-3 hover:bg-ink-200 transition-colors"
                >
                  <span
                    className="text-[11px] font-mono tabular-nums shrink-0 rounded-lg px-2 py-1 border"
                    style={{
                      background: 'rgba(var(--color-white), 0.04)',
                      color: 'rgba(var(--color-white), 0.5)',
                      borderColor: 'rgba(var(--color-white), 0.05)',
                    }}
                  >
                    #{String(c.idx + 1).padStart(3, '0')}
                  </span>
                  <div className="flex-1 min-w-0">
                    <div className="text-sm font-medium text-ink-800 truncate">{c.title || '(无标题)'}</div>
                  </div>
                  <span className="text-[11px] text-ink-500 tabular-nums shrink-0">{c.text_len} 字</span>
                  <span className={`shrink-0 transition-transform duration-200 ${isOpen ? 'rotate-180' : ''}`}>
                    <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="3" strokeLinecap="round" strokeLinejoin="round" className="text-ink-500"><path d="m6 9 6 6 6-6"/></svg>
                  </span>
                </button>

                {/* 展开：逐行文本标注 */}
                {isOpen && (
                  <div className="border-t border-ink-300/70 px-3 py-3 bg-ink-100">
                    {loadingDetail && (
                      <div className="text-center py-6 text-sm text-ink-500">
                        <span className="inline-block w-4 h-4 border-2 border-brand-500 border-t-transparent rounded-full animate-spin mr-2 align-middle" />
                        加载章节正文 + 对白归属…
                      </div>
                    )}
                    {!loadingDetail && chapterDetail && (
                      <>
                        {/* 角色图例 */}
                        {usedSpeakers.length > 0 && (
                          <div className="flex flex-wrap items-center gap-1.5 mb-3">
                            <span className="text-[11px] text-ink-500 mr-1">角色:</span>
                            {usedSpeakers.map(sp => {
                              const c = charColor(sp);
                              return (
                                <span key={sp}
                                  className="inline-flex items-center text-[11px] px-2 py-0.5 rounded-full border"
                                  style={{ background: c.bg, color: c.fg, borderColor: c.border }}
                                >
                                  {sp}
                                </span>
                              );
                            })}
                            <span className="inline-flex items-center gap-1 text-[11px] px-2 py-0.5 rounded-full border border-ink-300/70 bg-ink-200 text-ink-500">
                              N 旁白
                            </span>
                          </div>
                        )}

                        {/* 逐行渲染 */}
                        {lowConfidenceN > 0 && (
                          <div className="rounded-lg px-3 py-2 mb-2 text-[11px] border border-amber-500/40 bg-amber-500/10 text-amber-200">
                            本章有 <b>{lowConfidenceN}</b> 条对白归属置信度较低（黄色标记）——
                            归属错了会导致台词用错人的音色朗读，点击角色徽章可立即修正，修正后重新构建即可。
                          </div>
                        )}
                        <div className="space-y-1 max-h-[360px] overflow-y-auto pr-1 text-[13px] leading-relaxed">
                          {lines.map(l => {
                            if (!l.text.trim()) {
                              return <div key={l.key} className="h-2" />;
                            }
                            const isSpeech = !!l.speaker;
                            const c = isSpeech ? charColor(l.speaker!) : null;
                            const speechSegs = l.segments.filter(seg => seg.dlg);
                            const lowConf = speechSegs.some(seg => (seg.dlg?.confidence ?? 1) < 0.7);
                            const isEditing = editingLineKey === l.key;
                            const multiSpeaker = new Set(speechSegs.map(seg => seg.dlg?.speaker)).size > 1;
                            return (
                              <div
                                key={l.key}
                                className="flex gap-2 items-start py-1.5 px-2 rounded-lg transition-colors hover:bg-ink-200"
                              >
                                {isSpeech ? (
                                  <div className="w-6 shrink-0 text-right pt-0.5">
                                    <button
                                      className="text-[11px] font-bold rounded px-1 py-0.5 border cursor-pointer"
                                      style={{ background: c!.bg, color: c!.fg, borderColor: c!.border }}
                                      title={lowConf ? `${l.speaker}（置信度低，点击修正）` : `${l.speaker}（点击修正归属）`}
                                      aria-label={`修改 ${l.speaker} 的对白归属`}
                                      onClick={() => setEditingLineKey(prev => (prev === l.key ? null : l.key))}
                                    >
                                      <span
                                        className="block w-2.5 h-2.5 rounded-full mx-auto"
                                        style={{ background: c!.fg }}
                                      />
                                    </button>
                                  </div>
                                ) : (
                                  <div className="w-6 shrink-0 text-right pt-0.5">
                                    <span className="text-[11px] font-bold text-ink-500">N</span>
                                  </div>
                                )}
                                <div className="flex-1 min-w-0 text-ink-700">
                                  {isSpeech && (
                                    <>
                                      <span className="text-[11px] font-semibold mr-1" style={{ color: c!.fg }}>{l.speaker}</span>
                                      {lowConf && (
                                        <span className="text-[10px] mr-1 px-1.5 py-0.5 rounded-full border"
                                          style={{ color: 'rgb(252, 211, 77)', borderColor: 'rgba(245, 158, 11, 0.5)' }}
                                          title="该行至少一句对白置信度低于 70%，建议人工确认"
                                        >
                                          待确认
                                        </span>
                                      )}
                                    </>
                                  )}
                                  {l.segments.map((seg, segIdx) => {
                                    if (!seg.dlg) {
                                      return <span key={segIdx}>{seg.text}</span>;
                                    }
                                    const sc = charColor(seg.dlg.speaker);
                                    const confLow = seg.dlg.confidence < 0.7;
                                    return (
                                      <span key={segIdx}>
                                        {multiSpeaker && (
                                          <span className="text-[11px] font-semibold mr-1" style={{ color: sc.fg }}>
                                            {seg.dlg.speaker}
                                          </span>
                                        )}
                                        <mark
                                          title={`${seg.dlg.speaker} · 置信度 ${(seg.dlg.confidence * 100).toFixed(0)}%`}
                                          style={{
                                            background: sc.bg,
                                            color: sc.fg,
                                            borderBottom: `2px solid ${sc.border}`,
                                            borderLeft: confLow ? '1px solid rgba(245, 158, 11, 0.8)' : undefined,
                                            borderRadius: 3,
                                            padding: '0 2px',
                                          }}
                                        >
                                          {seg.text}
                                        </mark>
                                      </span>
                                    );
                                  })}
                                  {l.dlg?.instruction && (
                                    <div
                                      className="mt-0.5 text-[11px] text-ink-500 leading-snug"
                                      title="LLM 逐段生成的语音指令（豆包 2.0 context_texts），合成该段时下发给 TTS"
                                    >
                                      <span className="mr-1 px-1 py-0.5 rounded border border-ink-400 text-[10px]">指令</span>
                                      {l.dlg.instruction}
                                    </div>
                                  )}
                                  {isEditing && l.dlg && (
                                    <div className="mt-1.5 flex items-center gap-2 flex-wrap">
                                      <span className="text-[11px] text-ink-500">说话人改为：</span>
                                      <select
                                        className="input-base !py-1 !px-2 text-xs w-auto"
                                        defaultValue=""
                                        autoFocus
                                        onChange={e => {
                                          const sp = e.target.value;
                                          setEditingLineKey(null);
                                          if (sp && sp !== l.dlg!.speaker) onFixSpeaker(l.dlg!.id, sp);
                                        }}
                                      >
                                        <option value="">选择角色…</option>
                                        {characters.map(ch2 => (
                                          <option key={ch2.id} value={ch2.name}>{ch2.name}</option>
                                        ))}
                                      </select>
                                      <button className="text-[11px] text-ink-500 hover:text-ink-700" onClick={() => setEditingLineKey(null)}>
                                        取消
                                      </button>
                                    </div>
                                  )}
                                </div>
                              </div>
                            );
                          })}
                        </div>
                      </>
                    )}
                    {!loadingDetail && !chapterDetail && (
                      <div className="text-center py-6 text-xs text-ink-500">
                        该章节暂无对白归属数据（可能识别阶段未跑完）
                      </div>
                    )}
                  </div>
                )}
              </div>
            );
          })}
          {/* F-5：分批渲染的「加载更多」，避免一次性渲染数千个节点 */}
          {visibleCount < chapters.length && (
            <button
              className="btn-ghost w-full !py-2 text-xs"
              onClick={() => setVisibleCount(n => n + CHAPTERS_PAGE_SIZE)}
            >
              加载更多章节（还有 {chapters.length - visibleCount} 章）
            </button>
          )}
        </div>

        <div className="text-xs text-ink-500 pt-2 border-t border-ink-300/70">
          本章节页用于阅读与校对：展开章节查看逐行对白归属，音频播放和下载请到「构建」页。
        </div>
      </div>
    </div>
  );
}

// =================== Voices Tab ===================
function VoicesTab({
  project, voices, narratorDefault, playingKey, loadingVoice, previewError, onPreviewVoice, onReload,
}: {
  project: ProjectDetailResp;
  voices: Voice[];
  narratorDefault: Voice | undefined;
  playingKey: string | null;
  loadingVoice: string | null;
  previewError: string | null;
  onPreviewVoice: (voiceId: string, text: string, speed: number) => void;
  onReload: () => void;
}) {
  const [narratorVoice, setNarratorVoice] = useState<string>(
    voices.some(v => v.id === project.default_narrator_voice_id)
      ? project.default_narrator_voice_id! : narratorDefault?.id || ''
  );
  const [speed, setSpeed] = useState<number>(project.default_speed ?? 1.0);
  const [savingDefault, setSavingDefault] = useState(false);
  const [savedTip, setSavedTip] = useState(false);
  const [chars, setChars] = useState<CharacterWithVoice[]>(project.characters);

  useEffect(() => {
    setNarratorVoice(voices.some(v => v.id === project.default_narrator_voice_id)
      ? project.default_narrator_voice_id! : narratorDefault?.id || '');
    setSpeed(project.default_speed ?? 1.0);
    setChars(project.characters);
  }, [project.project_id, project.default_narrator_voice_id, project.default_speed, project.characters, narratorDefault]);

  const saveDefaults = async () => {
    setSavingDefault(true);
    try {
      await api.projectUpdate(project.project_id, {
        default_narrator_voice_id: narratorVoice,
        default_speed: speed,
      });
      setSavedTip(true);
      setTimeout(() => setSavedTip(false), 1500);
      await onReload();
    } catch (e: any) {
      alert(`保存失败: ${e?.message || e}`);
    } finally {
      setSavingDefault(false);
    }
  };

  const onChangeCharVoice = async (charId: number, voiceId: string) => {
    setChars(prev =>
      prev.map(c => (c.id === charId ? { ...c, assigned_voice_id: voiceId } : c))
    );
    try {
      await api.projectUpdateCharVoice(project.project_id, charId, voiceId);
    } catch (e: any) {
      alert(`保存角色音色失败: ${e?.message || e}`);
      setChars(prev =>
        prev.map(c =>
          c.id === charId
            ? { ...c, assigned_voice_id: project.characters.find(x => x.id === charId)?.assigned_voice_id || null }
            : c
        )
      );
    }
  };

  return (
    <div className="space-y-4">
      {previewError && (
        <div role="alert" className="rounded-lg border border-red-500/40 bg-red-500/10 px-4 py-3 text-sm text-red-200">
          {previewError}
        </div>
      )}
      <div className="glass-panel space-y-5 p-5 sm:p-6 relative overflow-hidden">
        <h3 className="font-semibold text-ink-800 flex items-center gap-2 relative">
          <div className="w-8 h-8 rounded-md grid place-items-center bg-brand-500/20 text-brand-300">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2"/></svg>
          </div>
          <div>
            <div>旁白音色 & 语速 <span className="text-xs text-ink-500 font-normal">（项目默认）</span></div>
          </div>
        </h3>
        <div className="relative">
          <div className="text-sm text-ink-700 mb-2">旁白音色</div>
          <VoicePicker
            voices={voices}
            value={narratorVoice}
            onChange={setNarratorVoice}
            onPreview={vid =>
              onPreviewVoice(
                vid,
                '这是一段旁白示例文本，用于试听所选音色的朗读效果。',
                speed
              )
            }
            isPlaying={playingKey === `voice_${narratorVoice}`}
            isLoading={loadingVoice === narratorVoice}
            playingVoiceId={playingKey?.startsWith('voice_') ? playingKey.slice(6) : null}
            loadingVoiceId={loadingVoice}
          />
        </div>

        <div className="relative">
          <div className="flex items-center justify-between mb-2">
            <span className="text-sm text-ink-700">语速</span>
            <span
              className="chip-soft font-mono tabular-nums text-brand-300"
            >
              {speed.toFixed(1)}x
            </span>
          </div>
          <div className="flex items-center gap-3">
            <span className="text-xs text-ink-500">0.5x</span>
            <div className="flex-1 relative">
              <input
                type="range"
                min={0.5}
                max={2.0}
                step={0.1}
                value={speed}
                onChange={e => setSpeed(parseFloat(e.target.value))}
                className="w-full h-2 rounded-full appearance-none cursor-pointer"
                style={{
                  background: `linear-gradient(90deg, rgb(var(--brand-500)) 0%, rgb(var(--brand-500)) ${((speed - 0.5) / 1.5) * 100}%, rgba(var(--color-white), 0.08) ${((speed - 0.5) / 1.5) * 100}%, rgba(var(--color-white), 0.08) 100%)`,
                }}
              />
            </div>
            <span className="text-xs text-ink-500">2.0x</span>
          </div>
        </div>

        <div className="flex items-center gap-3 relative">
          <button className="btn-primary" disabled={savingDefault} onClick={saveDefaults}>
            {savingDefault ? (
              <>
                <span className="inline-block w-4 h-4 border-2 border-ink-400/70 border-t-white rounded-full animate-spin" />
                保存中…
              </>
            ) : (
              <>
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z"/><polyline points="17 21 17 13 7 13 7 21"/><polyline points="7 3 7 8 15 8"/></svg>
                保存为项目默认
              </>
            )}
          </button>
          {savedTip && (
            <span className="text-xs text-emerald-400 flex items-center gap-1">
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="3" strokeLinecap="round" strokeLinejoin="round"><path d="M20 6 9 17l-5-5"/></svg>
              已保存
            </span>
          )}
        </div>
      </div>

      <div className="glass-panel space-y-4">
        <h3 className="font-semibold text-ink-800 flex items-center gap-2">
          <div className="w-8 h-8 rounded-md grid place-items-center bg-brand-500/20 text-brand-300">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>
          </div>
          角色音色
          <span className="chip-soft">{chars.length} 个角色</span>
        </h3>
        <div className="text-xs text-ink-500 -mt-1">
          语气无需手动设置：合成时按每句对白内容自动匹配（愤怒、悲伤、轻快……），角色只需选音色。
        </div>
        {chars.length === 0 ? (
          <div className="rounded-lg border border-dashed border-ink-300 p-10 text-center">
            <div className="mx-auto mb-3 w-14 h-14 rounded-lg grid place-items-center bg-ink-200 border border-ink-300 text-ink-500">
              <svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>
            </div>
            <div className="text-sm font-medium text-ink-700">还没有识别到角色</div>
            <div className="text-xs text-ink-500 mt-1">请先到「概览」触发识别，或直接导入章节系统会自动识别角色</div>
          </div>
        ) : (
          <div className="grid md:grid-cols-2 gap-3">
            {chars.map(c => {
              const vid = c.assigned_voice_id || '';
              const genderColor =
                c.gender === '男' ? 'rgb(var(--status-info-bg))'
                : c.gender === '女' ? 'rgb(var(--status-error-bg))'
                : 'rgb(var(--brand-500))';
              return (
                <div
                  key={c.id}
                  className="rounded-lg border border-ink-300/70 bg-ink-100 p-4 space-y-3
                    hover:border-brand-500/30 hover:bg-ink-200 transition-all animate-fade-in group"
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="flex items-start gap-3 min-w-0">
                      <div className="min-w-0">
                        <div className="font-semibold text-ink-800 truncate">{c.name}</div>
                        <div className="text-[11px] text-ink-500 mt-0.5">
                          {[c.gender, c.age, c.personality].filter(Boolean).join(' · ') || '—'}
                        </div>
                      </div>
                    </div>
                    <span
                      className="chip shrink-0 text-[11px]"
                      style={{
                        background: `${genderColor}22`,
                        color: `${genderColor}ee`,
                        border: `1px solid ${genderColor}44`,
                      }}
                    >
                      {c.gender || '—'}
                    </span>
                  </div>
                  <VoicePicker
                    voices={voices}
                    value={vid}
                    onChange={id => onChangeCharVoice(c.id, id)}
                    onPreview={id =>
                      onPreviewVoice(
                        id,
                        `你好，我是${c.name}，很高兴认识你。`,
                        speed
                      )
                    }
                    isPlaying={playingKey === `voice_${vid}`}
                    isLoading={loadingVoice === vid}
                    playingVoiceId={playingKey?.startsWith('voice_') ? playingKey.slice(6) : null}
                    loadingVoiceId={loadingVoice}
                    compact
                  />
                </div>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
}

// =================== Builds Tab ===================
function BuildsTab({
  projectId, project, builds, voices, narratorDefault, playingKey, loadingVoice, previewError, onPreviewVoice, onDismissPreview,
  onPlayChapter, onDownloadMp3, onDownloadLrc, activeTrackId, playerPlaying, playerLoadingId, onReload, player,
}: {
  projectId: string;
  project: ProjectDetailResp;
  builds: BuildListItem[];
  voices: Voice[];
  narratorDefault: Voice | undefined;
  playingKey: string | null;
  loadingVoice: string | null;
  previewError: string | null;
  onPreviewVoice: (voiceId: string, text: string, speed: number) => void;
  onDismissPreview: () => void;
  onPlayChapter: (buildId: string | null, item: PlaylistItem) => void;
  onDownloadMp3: (buildId: string | null, idx: number) => void;
  onDownloadLrc: (buildId: string | null, idx: number) => void;
  activeTrackId: string | null;
  playerPlaying: boolean;
  playerLoadingId: string | null;
  onReload: () => void;
  player: PlayerSlotProps;
}) {
  const [showCreate, setShowCreate] = useState(false);
  const [expandedId, setExpandedId] = useState<string | null>(null);
  // 项目累计供应商用量（LLM prepare + TTS build）
  const [usage, setUsage] = useState<ProjectUsageResp | null>(null);

  const hasRunning = builds.some(b => isBuildRunning(b.status));

  useEffect(() => {
    api.projectUsage(projectId)
      .then(setUsage)
      .catch(() => { /* 静默：用量仅展示用 */ });
  }, [projectId]);

  useEffect(() => {
    if (!hasRunning) return;
    const timer = setInterval(() => {
      onReload();
    }, 2000);
    return () => clearInterval(timer);
  }, [hasRunning, onReload]);

  const onCreateSuccess = async () => {
    onDismissPreview();
    setShowCreate(false);
    await onReload();
  };

  return (
    <div className="space-y-4">
      <div className="glass-panel flex items-center justify-between gap-3 flex-wrap p-5 sm:p-6 relative overflow-hidden">
        <div className="flex items-start gap-3 min-w-0">
          <div className="w-10 h-10 rounded-md grid place-items-center shrink-0 bg-brand-600 text-white">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>
          </div>
          <div className="min-w-0">
            <h3 className="font-semibold text-ink-800">构建</h3>
            <p className="text-sm text-ink-500 mt-0.5 max-w-xl">
              每次构建都会按当前角色音色 + 旁白 + 语速合成所有章节 MP3，可单独下载或打包 ZIP。
            </p>
            {usage && (
              <p className="text-[11px] text-ink-500 mt-1" title="来自 UsageEvent 汇总：prepare 阶段 LLM 调用 + build 阶段 TTS 真实调用（缓存命中不计）">
                项目累计用量：
                LLM {usage.llm_calls} 次 / {usage.llm_chars.toLocaleString()} 字
                · TTS {usage.tts_calls} 次 / {usage.tts_chars.toLocaleString()} 字
              </p>
            )}
          </div>
        </div>
        <button
          className="btn-primary shrink-0 relative"
          onClick={() => setShowCreate(true)}
          disabled={project.chapter_count === 0}
          title={project.chapter_count === 0 ? '请先识别章节' : '启动一次构建'}
        >
          <svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><path d="M8 5.14v13.72a1 1 0 0 0 1.54.84l10.29-6.86a1 1 0 0 0 0-1.68L9.54 4.3A1 1 0 0 0 8 5.14z"/></svg>
          开始生成
        </button>
      </div>

      {builds.length === 0 ? (
        <div className="glass-panel text-center py-16 text-ink-500">
          <div className="mx-auto mb-3 w-14 h-14 rounded-lg grid place-items-center bg-ink-200 border border-ink-300 text-ink-500">
            <svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>
          </div>
          <div className="text-sm font-medium text-ink-700">还没有构建记录</div>
          <div className="text-xs text-ink-500 mt-1">
            配置好角色音色后，点击上方「开始生成」启动第一次构建
          </div>
        </div>
      ) : (
        <div className="space-y-3">
          {builds.map(b => (
            <BuildRow
              key={b.build_id}
              projectId={projectId}
              item={b}
              expanded={expandedId === b.build_id}
              onToggleExpand={() =>
                setExpandedId(prev => (prev === b.build_id ? null : b.build_id))
              }
              onPlayChapter={onPlayChapter}
              onDownloadMp3={onDownloadMp3}
              onDownloadLrc={onDownloadLrc}
              activeTrackId={activeTrackId}
              playerPlaying={playerPlaying}
              playerLoadingId={playerLoadingId}
              onReload={onReload}
              player={player}
            />
          ))}
        </div>
      )}

      {showCreate && (
        <CreateBuildModal
          projectId={projectId}
          project={project}
          existingBuilds={builds}
          voices={voices}
          narratorDefault={narratorDefault}
          playingKey={playingKey}
          loadingVoice={loadingVoice}
          previewError={previewError}
          onPreviewVoice={onPreviewVoice}
          onClose={() => { onDismissPreview(); setShowCreate(false); }}
          onCreated={onCreateSuccess}
          onHistoryChanged={onReload}
        />
      )}
    </div>
  );
}

function BuildRow({
  projectId, item, expanded, onToggleExpand,
  onPlayChapter, onDownloadMp3, onDownloadLrc, activeTrackId, playerPlaying, playerLoadingId, onReload, player,
}: {
  projectId: string;
  item: BuildListItem;
  expanded: boolean;
  onToggleExpand: () => void;
  onPlayChapter: (buildId: string | null, item: PlaylistItem) => void;
  onDownloadMp3: (buildId: string | null, idx: number) => void;
  onDownloadLrc: (buildId: string | null, idx: number) => void;
  activeTrackId: string | null;
  playerPlaying: boolean;
  playerLoadingId: string | null;
  onReload: () => void;
  player: PlayerSlotProps;
}) {
  const [detail, setDetail] = useState<BuildDetailResp | null>(null);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [retrying, setRetrying] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [pausing, setPausing] = useState(false);

  const pct =
    item.total_chapters > 0
      ? Math.round((item.completed_chapters / item.total_chapters) * 100)
      : 0;
  const isRunning = isBuildRunning(item.status);

  const loadDetail = async () => {
    setLoadingDetail(true);
    try {
      const d = await api.buildGet(projectId, item.build_id);
      setDetail(d);
    } catch (e: any) {
      console.error('load build detail:', errToLog(e));
    } finally {
      setLoadingDetail(false);
    }
  };

  useEffect(() => {
    if (expanded && !detail && !loadingDetail) {
      loadDetail();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [expanded]);

  useEffect(() => {
    if (!expanded || !isRunning) return;
    const t = setInterval(loadDetail, 2000);
    return () => clearInterval(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [expanded, isRunning]);

  const onDelete = async () => {
    if (!window.confirm('确认删除该构建及全部已生成内容吗？章节 MP3、LRC、ZIP、预告片和时间轴会从本地及已配置的对象存储中删除，操作不可恢复。')) return;
    setDeleting(true);
    try {
      await api.buildDelete(projectId, item.build_id);
      await onReload();
    } catch (e: any) {
      alert(`删除失败: ${e?.message || e}`);
    } finally {
      setDeleting(false);
    }
  };

  // 暂停 / 继续合成（同一 Build 断点续跑，已完成章跳过）
  const onPause = async () => {
    setPausing(true);
    try {
      await api.buildPause(projectId, item.build_id);
      await onReload();
    } catch (e: any) {
      alert(`暂停失败: ${e?.message || e}`);
    } finally {
      setPausing(false);
    }
  };
  const onResume = async () => {
    setPausing(true);
    try {
      await api.buildResume(projectId, item.build_id);
      await onReload();
    } catch (e: any) {
      alert(`继续失败: ${e?.message || e}`);
    } finally {
      setPausing(false);
    }
  };

  // 失败章重试：生成新 build，成功章节复用原 MP3，mode/tts_provider 原样继承
  const canRetryBuild =
    !isRunning &&
    (item.status === 'failed' || item.status === 'partial_success') &&
    (item.status === 'failed' ||
      (detail?.failed_chapters?.length ?? 0) + (item.total_chapters - item.completed_chapters) > 0);
  const onRetryFailed = async () => {
    setRetrying(true);
    try {
      await api.buildRetryFailed(projectId, item.build_id);
      await onReload();
    } catch (e: any) {
      alert(`重试失败: ${e?.message || e}`);
    } finally {
      setRetrying(false);
    }
  };

  const pctBarBg =
    BUILD_DONE_STATES.includes(item.status)
      ? 'rgb(var(--status-ready-bg))'
      : item.status === 'failed'
      ? 'rgb(var(--status-error-bg))'
      : isRunning
      ? 'rgb(var(--status-warn-bg))'
      : 'rgb(var(--brand-500))';

  return (
    <div className="glass-panel space-y-3 animate-fade-in p-5 relative overflow-hidden">
      <div className="flex items-center gap-3 flex-wrap relative">
        <button
          className="inline-flex items-center gap-1.5 text-xs px-3 py-1.5 rounded-md
            border border-ink-300/70 bg-ink-200 text-ink-600
            hover:border-brand-500/30 hover:bg-brand-500/10 hover:text-brand-300
            transition-colors shrink-0"
          onClick={onToggleExpand}
          title={expanded ? '收起章节列表' : '展开查看章节'}
        >
          {expanded ? '收起章节' : '展开章节'}
          <span className={`inline-block transition-transform duration-200 ${expanded ? 'rotate-180' : ''}`}>
            <svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="3" strokeLinecap="round" strokeLinejoin="round"><path d="m6 9 6 6 6-6"/></svg>
          </span>
        </button>
        <StatusBadge status={item.status} />
        <span className="text-sm text-ink-600 tabular-nums">
          {item.completed_chapters} / {item.total_chapters} 章 · {pct}%
        </span>
        {!!item.tts_calls && (
          <span className="text-[11px] text-ink-500 tabular-nums" title="本次构建实际调用 TTS 的次数（缓存命中不计）">
            TTS {item.tts_calls} 次
          </span>
        )}
        {isRunning && item.started_at && (
          <span className="chip"
            style={{
              background: 'rgba(var(--status-warn-bg), 0.18)',
              color: 'rgb(var(--status-warn-fg))',
              border: '1px solid rgba(var(--status-warn-bg), 0.3)',
            }}
          >
            <span className="inline-block w-1.5 h-1.5 rounded-full bg-amber-400 animate-pulse mr-1" />
            {(() => {
              // H-4：优先用服务端结构化进度（phase 徽标 + 真实速率 + 平滑 ETA）。
              // 老构建（无 meta）或尚无速率样本（<2 章）时，回退到基于
              // 已耗时/百分比的线性外推（naive）。
              const m = item.meta;
              const phaseLabel =
                m?.phase === 'packaging'
                  ? `打包中${(m.shard_total ?? 0) > 1 ? ` ${m.shard_done ?? 0}/${m.shard_total} 卷` : ''}`
                  : '合成中';
              const parts: string[] = [phaseLabel];
              const rate = m?.rate_ch_per_min;
              if (rate && rate > 0) parts.push(`${rate} 章/分`);
              const eta = m?.eta_secs;
              if (eta != null && eta > 0) {
                const mm = Math.floor(eta / 60);
                const ss = Math.round(eta % 60);
                parts.push(`预计剩余 ${mm}分${ss}秒`);
              } else if (m?.phase === 'packaging') {
                parts.push('整理产物中…');
              } else if (!rate || rate <= 0) {
                const elapsed = (Date.now() - parseTime(item.started_at).getTime()) / 1000;
                const remaining = elapsed > 0 && pct > 0 ? (elapsed / pct) * (100 - pct) : 0;
                if (remaining > 0) {
                  const mm = Math.floor(remaining / 60);
                  const ss = Math.round(remaining % 60);
                  parts.push(`预计剩余 ${mm}分${ss}秒`);
                } else {
                  parts.push('计算中…');
                }
              }
              return parts.join(' · ');
            })()}
          </span>
        )}
        <span className="text-xs text-ink-500 ml-auto tabular-nums shrink-0">
          {relativeTime(item.created_at)}
        </span>
        {canRetryBuild && (
          <button
            onClick={onRetryFailed}
            disabled={retrying}
            className="inline-flex items-center justify-center shrink-0 rounded-md
              border border-amber-500/30 bg-amber-500/10 text-amber-300
              hover:border-amber-500/50 hover:bg-amber-500/20
              transition-all duration-150 disabled:opacity-40 disabled:cursor-not-allowed"
            style={{ width: 34, height: 34 }}
            title="重试失败章节或打包（生成新构建，成功章节复用原音频）"
          >
            {retrying ? (
              <span className="inline-block w-3.5 h-3.5 border-2 border-amber-400 border-t-transparent rounded-full animate-spin" />
            ) : (
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><polyline points="21 3 21 9 15 9"/></svg>
            )}
          </button>
        )}
        {isRunning && (
          <button
            onClick={onPause}
            disabled={pausing}
            className="inline-flex items-center justify-center shrink-0 rounded-md
              border border-amber-500/30 bg-amber-500/10 text-amber-300
              hover:border-amber-500/50 hover:bg-amber-500/20 transition-all duration-150 disabled:opacity-40"
            style={{ width: 34, height: 34 }}
            title="暂停构建（当前章完成后停止，可继续；断点续跑）"
          >
            {pausing ? (
              <span className="inline-block w-3.5 h-3.5 border-2 border-amber-400 border-t-transparent rounded-full animate-spin" />
            ) : (
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><rect x="6" y="4" width="4" height="16"/><rect x="14" y="4" width="4" height="16"/></svg>
            )}
          </button>
        )}
        {item.status === 'paused' && (
          <button
            onClick={onResume}
            disabled={pausing}
            className="inline-flex items-center justify-center shrink-0 rounded-md
              border border-emerald-500/30 bg-emerald-500/10 text-emerald-300
              hover:border-emerald-500/50 hover:bg-emerald-500/20 transition-all duration-150 disabled:opacity-40"
            style={{ width: 34, height: 34 }}
            title="继续合成（同一 Build 断点续跑，已完成章跳过）"
          >
            {pausing ? (
              <span className="inline-block w-3.5 h-3.5 border-2 border-emerald-400 border-t-transparent rounded-full animate-spin" />
            ) : (
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><polygon points="5 3 19 12 5 21 5 3"/></svg>
            )}
          </button>
        )}
        <button
          onClick={onDelete}
          disabled={deleting}
          className="inline-flex items-center justify-center shrink-0 rounded-md
            border border-ink-300/70 bg-ink-200 text-ink-500
            hover:border-red-500/40 hover:bg-red-500/15 hover:text-red-300
            transition-all duration-150"
          style={{ width: 34, height: 34 }}
          title="删除 build"
        >
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M3 6h18"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6"/><path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>
        </button>
        </div>

      <div className="progress-track h-2">
        <div
          className="h-full rounded-full transition-all duration-500"
          style={{ width: `${pct}%`, backgroundColor: pctBarBg }}
        />
      </div>

      {expanded && (
        <div className="pt-1 mt-1 border-t border-ink-300/70">
          {loadingDetail && !detail ? (
            <div className="text-center py-4 text-sm text-ink-500">
              <span className="inline-block w-4 h-4 border-2 border-brand-500 border-t-transparent rounded-full animate-spin mr-2 align-middle" />
              加载章节列表…
            </div>
          ) : detail ? (
            <BuildDetailContent
              detail={detail}
              projectId={projectId}
              onPlayChapter={onPlayChapter}
              onDownloadMp3={onDownloadMp3}
              onDownloadLrc={onDownloadLrc}
              activeTrackId={activeTrackId}
              playerPlaying={playerPlaying}
              playerLoadingId={playerLoadingId}
              onReload={onReload}
              player={player}
            />
          ) : (
            <div className="text-sm text-ink-500">加载失败</div>
          )}
        </div>
      )}

    </div>
  );
}

function BuildDetailContent({
  detail, projectId, onPlayChapter, onDownloadMp3, onDownloadLrc,
  activeTrackId, playerPlaying, playerLoadingId, onReload, player,
}: {
  detail: BuildDetailResp;
  projectId: string;
  onPlayChapter: (buildId: string | null, item: PlaylistItem) => void;
  onDownloadMp3: (buildId: string | null, idx: number) => void;
  onDownloadLrc: (buildId: string | null, idx: number) => void;
  activeTrackId: string | null;
  playerPlaying: boolean;
  playerLoadingId: string | null;
  onReload: () => void;
  player: PlayerSlotProps;
}) {
  // F-7：ZIP 可能是多分片，按分片下标存放签名 URL
  const [zipUrls, setZipUrls] = useState<Record<number, string>>({});
  const [zipDialogOpen, setZipDialogOpen] = useState(false);
  const zipShards = detail.zip_shards ?? [];
  // F-5：分批渲染 + 只签发可见区间
  // H-5：质检可疑章重跑（单章 / 全部）
  const [rerunning, setRerunning] = useState(false);
  const quality = detail.quality_report ?? null;
  const isDoneState = BUILD_DONE_STATES.includes(detail.status);
  const qualityReasonLabels: Record<string, string> = {
    duration_anomaly: '时长/字数比异常',
    dialogue_missed: '对白漏识别',
    empty_dialogue: '空对白',
    many_unknown_speakers: '默认/未知说话人偏多',
    low_confidence_speakers: '低置信说话人偏多',
  };
  const qualityReasonCounts = (quality?.suspicious ?? []).reduce<Record<string, number>>((acc, s) => {
    for (const r of s.reasons ?? []) acc[r] = (acc[r] || 0) + 1;
    return acc;
  }, {});

  const onRerunChapters = async (chapters: number[]) => {
    if (!chapters.length) return;
    if (!window.confirm(`确定重跑 ${chapters.map(c => c + 1).join('、')} 章？其余章节将复用现有音频。`)) return;
    setRerunning(true);
    try {
      await api.buildRetryFailed(projectId, detail.build_id, chapters);
      await onReload();
    } catch (e: any) {
      alert(`重跑失败: ${e?.message || e}`);
    } finally {
      setRerunning(false);
    }
  };

  // 只为整书 ZIP 签发下载地址；章节音频改为点击播放时单章签发，避免 COS 预取。
  useEffect(() => {
    let cancelled = false;
    const shards = detail.zip_shards ?? [];
    if (shards.length === 0) return;
    const run = async () => {
      const updates: Record<number, string> = {};
      for (const s of shards) {
        try {
          updates[s.idx] = await api.buildDownloadAll(projectId, detail.build_id, s.idx);
        } catch (e) {
          console.warn('sign zip url failed', s.idx, e);
        }
      }
      if (!cancelled && Object.keys(updates).length) {
        setZipUrls(prev => ({ ...prev, ...updates }));
      }
    };
    run();
    return () => { cancelled = true; };
  }, [detail.build_id, projectId, (detail.zip_shards ?? []).length]);

  return (
    <div className="space-y-3">
      <div className="flex items-center gap-3 flex-wrap text-xs text-ink-500">
        <span className="chip-soft">语速 {detail.speed?.toFixed(1) ?? '1.0'}x</span>
        <span className="chip-soft">总时长 {formatDuration(detail.total_duration_sec)}</span>
        <span className="chip-soft">总大小 {formatSize(detail.total_size_kb ? detail.total_size_kb * 1024 : null)}</span>
        {!!detail.tts_calls && (
          <span className="chip-soft" title="本次构建实际调用 TTS 供应商的次数与字符数（缓存命中不计）">
            TTS {detail.tts_calls} 次 / {detail.tts_chars?.toLocaleString()} 字
          </span>
        )}
        {zipShards.length > 0 && (
          <button
            onClick={() => setZipDialogOpen(true)}
            className="btn-primary !py-1.5 !px-3 text-xs ml-auto"
            title={zipShards.length > 1 ? `下载整书 ZIP（共 ${zipShards.length} 卷）` : '下载全部 ZIP'}
          >
            <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round" className="mr-1"><rect x="2" y="7" width="13" height="13" rx="2"/><path d="M8 7V5a2 2 0 0 1 2-2h4.586a1 1 0 0 1 .707.293l5.414 5.414a1 1 0 0 1 .293.707V18a2 2 0 0 1-2 2"/></svg>
            {zipShards.length > 1 ? `下载分卷 ZIP（${zipShards.length}）` : '下载全部 ZIP'}
          </button>
        )}
      </div>

      {/* 历史构建的分卷 ZIP 下载列表；新构建仅生成整书 ZIP。 */}
      {zipShards.length > 1 && (
        <div className="rounded-lg border border-ink-300/70 bg-ink-200 p-3 space-y-2">
          <div className="text-xs text-ink-600">
            分卷下载（每卷自包含，可单独解压）：
          </div>
          <div className="flex flex-wrap gap-2">
            {zipShards.map(s => (
              <a
                key={s.idx}
                className="btn-ghost !py-1.5 !px-3 text-xs tabular-nums"
                href={zipUrls[s.idx] ?? undefined}
                download
                aria-disabled={!zipUrls[s.idx]}
                title={zipUrls[s.idx] ? `下载 ${s.filename}` : '正在签发下载地址…'}
              >
                第{String(s.start_chapter).padStart(3, '0')}-{String(s.end_chapter).padStart(3, '0')}章
                {s.size_kb ? <span className="text-ink-500 ml-1">{formatSize(s.size_kb * 1024)}</span> : null}
              </a>
            ))}
          </div>
        </div>
      )}

      {detail.progress_msg && (
        <div className="text-xs text-ink-500 rounded-md bg-ink-200 px-3 py-2 border border-ink-300/70">
          {detail.progress_msg}
        </div>
      )}

      {/* H-5：终态质检报告（可疑章清单 + 逐章重跑 / 全部重跑） */}
      {isDoneState && quality && (quality.suspicious.length > 0 || quality.failed_n > 0) && (
        <div className="rounded-lg border border-amber-500/40 bg-amber-500/10 p-3 space-y-2">
          <div className="flex items-center justify-between gap-3 flex-wrap">
            <div className="text-xs text-amber-200">
              <span className="font-medium">质检报告</span>
              <span className="ml-2 text-amber-200/80">
                已检 {quality.checked_n} 章
                {quality.failed_n > 0 && ` · 失败 ${quality.failed_n} 章（静音占位）`}
                {quality.suspicious.length > 0 && ` · 可疑 ${quality.suspicious.length} 章`}
                {Object.entries(qualityReasonCounts).map(([r, n]) => (
                  <span key={r}> · {qualityReasonLabels[r] ?? r} {n}</span>
                ))}
              </span>
            </div>
            {quality.suspicious.length > 0 && (
              <button
                onClick={() => onRerunChapters(quality.suspicious.map(s => s.chapter_idx))}
                disabled={rerunning}
                className="inline-flex items-center gap-1 rounded-md border border-amber-500/50 bg-amber-500/20
                  px-2.5 py-1 text-xs text-amber-100 hover:bg-amber-500/30
                  transition-colors disabled:opacity-40 disabled:cursor-not-allowed shrink-0"
              >
                {rerunning ? (
                  <span className="inline-block w-3 h-3 border-2 border-amber-300 border-t-transparent rounded-full animate-spin" />
                ) : (
                  <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><polyline points="21 3 21 9 15 9"/></svg>
                )}
                重跑全部可疑章
              </button>
            )}
          </div>
          {quality.suspicious.length > 0 && (
            <div className="text-[11px] text-amber-200/70">
              可疑判据包括：时长/字数比异常、对白漏识别、默认/未知说话人占比过高、低置信说话人偏多；每行会标注具体原因。点「重跑」只重合成该章，其余章复用。
            </div>
          )}
          {quality.suspicious.slice(0, 50).map(s => (
            <div
              key={s.chapter_idx}
              className="flex items-center gap-3 flex-wrap text-xs rounded-md bg-ink-200/70 border border-amber-500/20 px-3 py-1.5"
            >
              <span className="font-mono tabular-nums">第 {s.chapter_idx + 1} 章</span>
              <span className="text-ink-500 tabular-nums">{s.chars} 字</span>
              <span className="text-ink-500 tabular-nums">
                {s.duration_ms != null ? formatDuration(s.duration_ms / 1000) : '时长未知'}
              </span>
              <span className="text-amber-300 tabular-nums font-medium">
                {s.chars_per_sec != null ? `${s.chars_per_sec} 字/秒` : '比例异常'}
              </span>
              <span className="flex items-center gap-1 flex-wrap">
                {(s.reasons?.length ? s.reasons : ['duration_anomaly']).map(r => (
                  <span key={r} className="rounded border border-amber-500/30 bg-amber-500/10 px-1.5 py-0.5 text-[10px] text-amber-200/90">
                    {qualityReasonLabels[r] ?? r}
                  </span>
                ))}
              </span>
              <button
                onClick={() => onRerunChapters([s.chapter_idx])}
                disabled={rerunning}
                className="ml-auto rounded-md border border-amber-500/40 bg-amber-500/15
                  px-2 py-0.5 text-[11px] text-amber-100 hover:bg-amber-500/25
                  transition-colors disabled:opacity-40 disabled:cursor-not-allowed shrink-0"
              >
                重跑
              </button>
            </div>
          ))}
          {quality.suspicious.length > 50 && (
            <div className="text-[11px] text-amber-200/60">
              仅显示前 50 条，共 {quality.suspicious.length} 条可疑章（可「重跑全部可疑章」）。
            </div>
          )}
        </div>
      )}

      {/* 播放器固定在「构建信息」与「章节列表」之间：只有点过本章节才出现 */}
      {player.track?.buildId === detail.build_id ? (
        <AudioPlayerBar
          ref={player.playerRef}
          track={player.track}
          onClose={player.onClose}
          onPlayingChange={player.onPlayingChange}
          onNeedNewSrc={player.onNeedNewSrc}
          onDownload={player.onDownload}
        />
      ) : (
        <div className="flex h-9 items-center gap-1.5 px-0.5 text-[11px] text-ink-500">
          <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" aria-hidden>
            <path d="M8 5.14v13.72a1 1 0 0 0 1.54.84l10.29-6.86a1 1 0 0 0 0-1.68L9.54 4.3A1 1 0 0 0 8 5.14z" />
          </svg>
          {player.track
            ? '正在播放其他构建的章节，点下面的播放键可切到当前构建'
            : '点章节右侧的播放键试听，播放器会出现在这里'}
        </div>
      )}

      <ChapterPlaylist
        items={(detail.artifacts ?? []).map(a => ({
          id: `art_${a.chapter_idx}`,
          chapterIdx: a.chapter_idx,
          title: a.title || '(无标题)',
          meta: [
            a.duration_ms != null ? formatMs(a.duration_ms) : '',
            a.status === 'failed' ? '合成失败' : a.status === 'synthesizing' ? '合成中' : '',
          ].filter(Boolean).join(' · '),
          playable: a.status === 'done',
          status: a.status,
          error: a.error_msg,
        }))}
        activeId={activeTrackId}
        playing={playerPlaying}
        loadingId={playerLoadingId}
        onPlay={item => onPlayChapter(detail.build_id, item)}
        onDownloadMp3={item => onDownloadMp3(detail.build_id, item.chapterIdx)}
        onDownloadLrc={item => onDownloadLrc(detail.build_id, item.chapterIdx)}
        className="max-h-[500px] overflow-y-auto pr-1"
        emptyText="暂无章节产物"
      />

      <ZipDownloadDialog
        open={zipDialogOpen}
        onClose={() => setZipDialogOpen(false)}
        title="整书音频"
        shards={zipShards}
        urls={zipUrls}
      />
    </div>
  );
}

// =================== ZIP 下载弹窗 ===================
function ZipDownloadDialog({
  open, onClose, title, shards, urls,
}: {
  open: boolean;
  onClose: () => void;
  title: string;
  shards: ZipShard[];
  urls: Record<number, string>;
}) {
  if (!open || typeof document === 'undefined') return null;
  const ready = shards.filter(s => urls[s.idx]);
  const downloadAll = () => {
    let i = 0;
    const tick = () => {
      if (i >= shards.length) return;
      const s = shards[i++];
      const url = urls[s.idx];
      if (!url) { tick(); return; }
      const a = document.createElement('a');
      a.href = url;
      a.download = s.filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(tick, 600);
    };
    tick();
  };
  return createPortal(
    <div className="fixed inset-0 z-[100] flex items-center justify-center p-4" onClick={onClose}>
      <div className="absolute inset-0 bg-black/60 backdrop-blur-sm" />
      <div
        className="relative w-full max-w-lg rounded-xl border border-ink-300 bg-ink-100 shadow-2xl p-5 space-y-3"
        onClick={e => e.stopPropagation()}
      >
        <div className="flex items-start justify-between gap-3">
          <div>
            <div className="font-semibold text-ink-800">下载整书 ZIP</div>
            <div className="text-xs text-ink-500 mt-1">
              {title} · 共 {shards.length} 卷{shards.length > 1 ? '（受单包体积限制，按章节分卷；每卷自包含 MP3/LRC/SRT）' : '（整书单包）'}
            </div>
          </div>
          <button className="text-ink-500 hover:text-ink-800 text-lg leading-none" onClick={onClose} title="关闭">×</button>
        </div>
        <div className="space-y-2 max-h-[45vh] overflow-y-auto pr-1">
          {shards.map(s => (
            <div key={s.idx} className="flex items-center gap-2 rounded-lg border border-ink-300/70 bg-ink-200 px-3 py-2">
              <div className="min-w-0 flex-1">
                <div className="text-xs text-ink-700 tabular-nums">第 {String(s.start_chapter).padStart(3, '0')}–{String(s.end_chapter).padStart(3, '0')} 章</div>
                <div className="text-[11px] text-ink-500 truncate">{s.filename}</div>
              </div>
              <span className="text-[11px] text-ink-500 tabular-nums">{s.size_kb ? formatSize(s.size_kb * 1024) : ''}</span>
              <a
                className="btn-primary !py-1.5 !px-3 text-xs shrink-0"
                href={urls[s.idx] ?? undefined}
                download
                aria-disabled={!urls[s.idx]}
                onClick={e => { if (!urls[s.idx]) e.preventDefault(); }}
              >
                {urls[s.idx] ? '下载' : '签发中…'}
              </a>
            </div>
          ))}
        </div>
        <div className="flex justify-end gap-2 pt-1">
          <button className="btn-ghost" onClick={onClose}>关闭</button>
          <button className="btn-primary" onClick={downloadAll} disabled={ready.length === 0 || shards.length < 2}>
            下载全部分卷（{ready.length} 个）
          </button>
        </div>
      </div>
    </div>,
    document.body,
  );
}

// =================== Create Build Modal ===================
function CreateBuildModal({
  projectId, project, existingBuilds, voices, narratorDefault, playingKey, loadingVoice, previewError, onPreviewVoice, onClose, onCreated, onHistoryChanged,
}: {
  projectId: string;
  project: ProjectDetailResp;
  existingBuilds: BuildListItem[];
  voices: Voice[];
  narratorDefault: Voice | undefined;
  playingKey: string | null;
  loadingVoice: string | null;
  previewError: string | null;
  onPreviewVoice: (voiceId: string, text: string, speed: number) => void;
  onClose: () => void;
  onCreated: () => void;
  onHistoryChanged: () => void;
}) {
  const [narrator, setNarrator] = useState<string>(
    voices.some(v => v.id === project.default_narrator_voice_id)
      ? project.default_narrator_voice_id! : narratorDefault?.id || ''
  );
  const activeTts = voices[0]?.provider || '';
  const maleVoices = voices.filter(v => normalizeGender(v) === '男声');
  const femaleVoices = voices.filter(v => normalizeGender(v) === '女声');
  const [defaultMale, setDefaultMale] = useState(
    maleVoices.find(v => v.id !== narrator)?.id || ''
  );
  const [defaultFemale, setDefaultFemale] = useState(
    femaleVoices.find(v => v.id !== narrator)?.id || ''
  );
  useEffect(() => {
    if (!maleVoices.some(v => v.id === defaultMale && v.id !== narrator))
      setDefaultMale(maleVoices.find(v => v.id !== narrator)?.id || '');
    if (!femaleVoices.some(v => v.id === defaultFemale && v.id !== narrator))
      setDefaultFemale(femaleVoices.find(v => v.id !== narrator)?.id || '');
  }, [narrator, voices]);
  const [speed, setSpeed] = useState<number>(project.default_speed ?? 1.0);
  const [charVoices, setCharVoices] = useState<Record<string, string>>(() => {
    const m: Record<string, string> = {};
    project.characters.forEach(c => {
      if (c.assigned_voice_id && voices.some(v => v.id === c.assigned_voice_id))
        m[c.name] = c.assigned_voice_id;
    });
    return m;
  });
  // TTS 厂商由设置页激活项决定，弹窗只配置本次 Build 的音色。
  // 旁白情感/风格指令（本次构建快照；角色不绑定语气，对白语气按内容自动生成）
  const [narrEmotion, setNarrEmotion] = useState('');
  const [narrInstruction, setNarrInstruction] = useState('');
  const [showNarrAdvanced, setShowNarrAdvanced] = useState(false);
  // 合成前预估（零成本接口：章节/分段/时长/体积/LLM 调用量）
  const [estimate, setEstimate] = useState<BuildEstimateResp | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [clearPrevious, setClearPrevious] = useState(false);

  useEffect(() => {
    let cancelled = false;
    api.projectEstimate(projectId, project.default_speed ?? 1.0)
      .then(est => { if (!cancelled) setEstimate(est); })
      .catch(() => { /* 预估失败不影响创建，静默 */ });
    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectId]);

  const submit = async () => {
    setErr(null);
    if (!narrator) {
      setErr('请选择旁白音色');
      return;
    }
    if (!defaultMale || !defaultFemale || defaultMale === narrator || defaultFemale === narrator) {
      setErr('请选择与旁白不同的默认男声和女声');
      return;
    }
    if (clearPrevious && existingBuilds.some(b => isBuildRunning(b.status))) {
      setErr('旧构建仍在运行，请先取消并等待结束后再清理');
      return;
    }
    if (clearPrevious && !window.confirm(
      `将先删除此前 ${existingBuilds.length} 次构建的记录，以及本地和对象存储中的 MP3、LRC、ZIP 等全部产物，然后启动新构建。删除不可恢复；若新构建启动失败，旧产物也无法恢复。确定继续吗？`
    )) return;
    setBusy(true);
    try {
      if (clearPrevious) {
        for (const old of existingBuilds) {
          await api.buildDelete(projectId, old.build_id);
        }
      }
      await api.buildCreate(projectId, {
        voice_assignments: charVoices,
        narrator_voice_id: narrator,
        default_male_voice_id: defaultMale,
        default_female_voice_id: defaultFemale,
        speed,
        tts_provider: activeTts as 'doubao' | 'minimax',
        narrator_emotion: narrEmotion,
        narrator_instruction: narrInstruction.trim(),
      });
      onCreated();
    } catch (e: any) {
      setErr(String(e?.message || e));
      if (clearPrevious) await onHistoryChanged();
    } finally {
      setBusy(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center p-4 pt-4 sm:pt-6 animate-fade-in overflow-y-auto"
      style={{ background: 'rgba(0,0,0,0.72)' }}
      onClick={onClose}
    >
      <div
        className="glass-panel max-w-2xl w-full max-h-[calc(100vh-2rem)] overflow-y-auto p-5 sm:p-6 animate-scale-in relative mb-4"
        onClick={e => e.stopPropagation()}
      >

        <div className="flex items-center justify-between mb-5 relative">
          <div className="flex items-start gap-3 min-w-0">
            <div className="w-10 h-10 rounded-md grid place-items-center shrink-0 bg-brand-600 text-white">
              <svg width="17" height="17" viewBox="0 0 24 24" fill="currentColor"><path d="M8 5.14v13.72a1 1 0 0 0 1.54.84l10.29-6.86a1 1 0 0 0 0-1.68L9.54 4.3A1 1 0 0 0 8 5.14z"/></svg>
            </div>
            <div className="min-w-0">
              <h3 className="headline text-xl">启动新构建</h3>
              <p className="text-xs text-ink-500 mt-0.5">
                将合成 <b className="text-ink-800">{project.chapter_count}</b> 章 MP3
              </p>
            </div>
          </div>
          <button className="btn-ghost !px-2.5 !py-2 shrink-0" onClick={onClose}>
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M18 6 6 18"/><path d="m6 6 12 12"/></svg>
          </button>
        </div>

        <p className="text-sm text-ink-500 mb-5 relative">
          可在生成前做最后调整；保存到项目的默认配置不会被改动。
        </p>

        {previewError && (
          <div role="alert" className="rounded-lg border border-red-500/40 bg-red-500/10 px-4 py-3 mb-5 text-sm text-red-200">
            {previewError}
          </div>
        )}

        {existingBuilds.length > 0 && (
          <label className="flex items-start gap-2 rounded-lg border border-ink-300/70 bg-ink-100 px-4 py-3 mb-5 text-sm text-ink-700 cursor-pointer">
            <input type="checkbox" checked={clearPrevious} onChange={e => setClearPrevious(e.target.checked)}
              disabled={busy || existingBuilds.some(b => isBuildRunning(b.status))} className="mt-1" />
            <span>删除此前 {existingBuilds.length} 次构建及全部产物
              <span className="block text-xs text-ink-500 mt-1">勾选后会先删除旧构建的本地文件和对象存储文件，再启动本次构建。默认保留旧构建。</span>
            </span>
          </label>
        )}

        {/* 合成前预估（零成本接口）：规模 / 时长 / 调用量参考 */}
        {estimate && (
          <div className="rounded-lg border border-ink-300/70 bg-ink-100 px-4 py-3 mb-5 relative">
            <div className="text-xs text-ink-500 mb-2 flex items-center gap-1.5">
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg>
              合成预估（冷缓存上限，缓存命中后实际调用量更低）
            </div>
            <div className="flex flex-wrap gap-1.5">
              <span className="chip-soft">共 {estimate.chapter_count} 章</span>
              <span className="chip-soft">{estimate.total_chars.toLocaleString()} 字</span>
              <span className="chip-soft">≈{estimate.est_tts_segments} 段 TTS 调用</span>
              <span className="chip-soft">≈{estimate.est_audio_minutes} 分钟音频</span>
              <span className="chip-soft">≈{estimate.est_zip_mb} MB</span>
              {activeTts === 'doubao' ? <span
                className="chip-soft"
                title={
                  `按豆包语音合成 ${estimate.price_per_char_cny} 元/字估算：`
                  + `计费字数 ${estimate.tts_chars.toLocaleString()} 字`
                  + '（实际下发给 TTS 的正文/对白/标题，含标点；语音指令文字不计费）。'
                  + '缓存命中的段落不再重复调用，实际费用会更低。'
                }
              >
                ≈¥{estimate.est_tts_cost_cny.toFixed(2)} 合成费用
              </span> : <span className="chip-soft">MiniMax 费用按官方计费字符结算</span>}
              {estimate.prepared
                ? <span className="chip-soft">已识别（无需再调 LLM）</span>
                : <span className="chip-soft">需先识别 ≈{estimate.est_llm_calls} 次 LLM</span>}
            </div>
          </div>
        )}

        <div className="space-y-5 relative">
          {/* 本次构建的未分配角色与对白兜底音色 */}
          <div className="space-y-2">
            <div className="text-sm text-ink-700 flex items-center gap-2">
              <span className="w-6 h-6 rounded-lg grid place-items-center bg-brand-500/20 text-brand-300 text-xs">1</span>
              默认音色
            </div>
            <div className="grid sm:grid-cols-2 gap-3">
              <div><div className="text-xs text-ink-500 mb-1">男声（未知性别也使用男声）</div>
                <VoicePicker voices={maleVoices.filter(v => v.id !== narrator)} value={defaultMale}
                  onChange={setDefaultMale}
                  onPreview={id => onPreviewVoice(id, '你好，这是一段默认男声音色的试听示例。', speed)}
                  isPlaying={playingKey === `voice_${defaultMale}`} isLoading={loadingVoice === defaultMale}
                  playingVoiceId={playingKey?.startsWith('voice_') ? playingKey.slice(6) : null}
                  loadingVoiceId={loadingVoice} /></div>
              <div><div className="text-xs text-ink-500 mb-1">女声</div>
                <VoicePicker voices={femaleVoices.filter(v => v.id !== narrator)} value={defaultFemale}
                  onChange={setDefaultFemale}
                  onPreview={id => onPreviewVoice(id, '你好，这是一段默认女声音色的试听示例。', speed)}
                  isPlaying={playingKey === `voice_${defaultFemale}`} isLoading={loadingVoice === defaultFemale}
                  playingVoiceId={playingKey?.startsWith('voice_') ? playingKey.slice(6) : null}
                  loadingVoiceId={loadingVoice} /></div>
            </div>
          </div>

          <div className="space-y-2">
            <div className="text-sm text-ink-700 flex items-center gap-2">
              <span className="w-6 h-6 rounded-lg grid place-items-center bg-brand-500/20 text-brand-300 text-xs">2</span>
              旁白音色
            </div>
            <VoicePicker
              voices={voices}
              value={narrator}
              onChange={setNarrator}
              onPreview={id => onPreviewVoice(id, '这是一段旁白示例文本，用于试听所选音色的朗读效果。', speed)}
              isPlaying={playingKey === `voice_${narrator}`} isLoading={loadingVoice === narrator}
              playingVoiceId={playingKey?.startsWith('voice_') ? playingKey.slice(6) : null}
              loadingVoiceId={loadingVoice}
            />
            {/* 旁白情感/语气（可选） */}
            <div className="rounded-lg border border-ink-300/70 bg-ink-100 p-3 space-y-2">
                <button
                  type="button"
                  className="text-xs text-ink-600 hover:text-brand-300 flex items-center gap-1"
                  onClick={() => setShowNarrAdvanced(v => !v)}
                >
                  <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round" className={`transition-transform ${showNarrAdvanced ? 'rotate-90' : ''}`}><polyline points="9 18 15 12 9 6"/></svg>
                  旁白情感与语气（高级，可选）
                  {(narrEmotion || narrInstruction.trim()) && (
                    <span className="chip-soft !py-0 !px-1.5 !text-[10px] text-brand-300">已配置</span>
                  )}
                </button>
                {showNarrAdvanced && (
                  <div className="flex flex-col gap-2">
                    <select
                      className="input-base !py-1.5 !px-2 text-xs w-32"
                      value={narrEmotion}
                      onChange={e => setNarrEmotion(e.target.value)}
                      title="旁白情感（MiniMax 官方枚举；豆包同样支持）"
                    >
                      {EMOTION_PRESETS.map(p => (
                        <option key={p.value} value={p.value}>{p.label}</option>
                      ))}
                    </select>
                    {activeTts === 'doubao' && <input
                      type="text"
                      className="input-base !py-1.5 !px-2 text-xs"
                      placeholder="旁白语气指令（豆包），如：沉稳、略带悬念的讲述感"
                      value={narrInstruction}
                      onChange={e => setNarrInstruction(e.target.value)}
                      maxLength={200}
                    />}
                  </div>
                )}
              </div>
          </div>

          <div className="space-y-2">
            <div className="flex items-center justify-between mb-1">
              <div className="text-sm text-ink-700 flex items-center gap-2">
                <span className="w-6 h-6 rounded-lg grid place-items-center bg-brand-500/20 text-brand-300 text-xs">3</span>
                语速
              </div>
              <span className="chip-soft font-mono tabular-nums text-brand-300">
                {speed.toFixed(1)}x
              </span>
            </div>
            <div className="flex items-center gap-3">
              <span className="text-xs text-ink-500">0.5x</span>
              <div className="flex-1 relative">
                <input
                  type="range"
                  min={0.5}
                  max={2.0}
                  step={0.1}
                  value={speed}
                  onChange={e => setSpeed(parseFloat(e.target.value))}
                  className="w-full h-2 rounded-full appearance-none cursor-pointer"
                  style={{
                    background: `linear-gradient(90deg, rgb(var(--brand-500)) 0%, rgb(var(--brand-500)) ${((speed - 0.5) / 1.5) * 100}%, rgba(var(--color-white), 0.08) ${((speed - 0.5) / 1.5) * 100}%, rgba(var(--color-white), 0.08) 100%)`,
                  }}
                />
              </div>
              <span className="text-xs text-ink-500">2.0x</span>
            </div>
          </div>

          {project.characters.length > 0 && (
            <div className="space-y-2.5">
              <div className="text-sm text-ink-700 flex items-center gap-2">
                <span className="w-6 h-6 rounded-lg grid place-items-center bg-brand-500/20 text-brand-300 text-xs">4</span>
                角色音色
                <span className="chip-soft ml-1">{project.characters.length} 个角色</span>
                <span className="ml-auto text-[11px] text-ink-500">已使用项目当前配置</span>
              </div>
              <div className="grid md:grid-cols-2 gap-2.5 max-h-[300px] overflow-y-auto pr-1 p-1">
                {project.characters.map(c => {
                  return (
                    <div
                      key={c.id}
                      className="rounded-lg border border-ink-300/70 bg-ink-100 p-3 space-y-2 hover:border-ink-400 hover:bg-ink-200 transition-all"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <div className="flex items-center gap-2 min-w-0">
                          <div className="min-w-0">
                            <span className="font-medium text-sm text-ink-800 truncate block">{c.name}</span>
                            <span className="text-[11px] text-ink-500">{c.gender || '—'}</span>
                          </div>
                        </div>
                      </div>
                      <select
                        className="w-full text-sm !py-1.5"
                        value={charVoices[c.name] || ''}
                        onChange={e =>
                          setCharVoices(prev => ({ ...prev, [c.name]: e.target.value }))
                        }
                      >
                        <option value="">未分配（使用对应性别的默认音色）</option>
                        {voices.map(v => (
                          <option key={v.id} value={v.id}>
                            {v.name} ({normalizeGender(v)})
                          </option>
                        ))}
                      </select>
                    </div>
                  );
                })}
              </div>
            </div>
          )}
        </div>

        {err && (
          <div className="mt-5 rounded-lg border border-red-500/40 bg-red-500/10 px-4 py-3 text-sm text-red-200">
            {err}
          </div>
        )}

        <div className="flex justify-end gap-2 mt-6 relative">
          <button className="btn-ghost" onClick={onClose} disabled={busy}>
            取消
          </button>
          <button className="btn-primary" onClick={submit} disabled={busy}>
            {busy ? (
              <>
                <span className="inline-block w-4 h-4 border-2 border-ink-400/70 border-t-white rounded-full animate-spin" />
                启动中…
              </>
            ) : (
              <>
                <svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><path d="M8 5.14v13.72a1 1 0 0 0 1.54.84l10.29-6.86a1 1 0 0 0 0-1.68L9.54 4.3A1 1 0 0 0 8 5.14z"/></svg>
                开始生成
              </>
            )}
          </button>
        </div>
      </div>
    </div>
  );
}

// =================== Settings Tab ===================
function SettingsTab({
  project, voices, onReload,
}: {
  project: ProjectDetailResp;
  voices: Voice[];
  onReload: () => void;
}) {
  const [name, setName] = useState(project.name);
  const [description, setDescription] = useState(project.description || '');
  const [tagsInput, setTagsInput] = useState(project.tags || '');
  const [bookCategory, setBookCategory] = useState(project.book_category || '');
  const [sellingPoints, setSellingPoints] = useState((project.selling_points || '').slice(0, 20));
  const [narratorVoice, setNarratorVoice] = useState(
    voices.some(v => v.id === project.default_narrator_voice_id)
      ? project.default_narrator_voice_id! : ''
  );
  const [speed, setSpeed] = useState(project.default_speed ?? 1.0);

  const [saving, setSaving] = useState(false);
  const [generatingMetadata, setGeneratingMetadata] = useState(false);
  const [savedTip, setSavedTip] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const [deleting, setDeleting] = useState(false);

  useEffect(() => {
    setName(project.name);
    setDescription(project.description || '');
    setTagsInput(project.tags || '');
    setBookCategory(project.book_category || '');
    setSellingPoints((project.selling_points || '').slice(0, 20));
    setNarratorVoice(voices.some(v => v.id === project.default_narrator_voice_id)
      ? project.default_narrator_voice_id! : '');
    setSpeed(project.default_speed ?? 1.0);
  }, [project.project_id, project.name, project.description, project.tags, project.book_category, project.selling_points, project.default_narrator_voice_id, project.default_speed, voices]);

  const save = async () => {
    setErr(null);
    setSaving(true);
    try {
      // 后端 tags 是「逗号分隔字符串」，必须提交字符串（提交数组会被 Pydantic 判 422）
      const tags = normalizeTagsInput(tagsInput);
      await api.projectUpdate(project.project_id, {
        name: name.trim(),
        description,
        tags,
        book_category: bookCategory,
        selling_points: sellingPoints,
        default_narrator_voice_id: narratorVoice,
        default_speed: speed,
      });
      setSavedTip(true);
      setTimeout(() => setSavedTip(false), 1500);
      await onReload();
    } catch (e: any) {
      setErr(String(e?.message || e));
    } finally {
      setSaving(false);
    }
  };

  // 元数据是否已有产物：看真实字段（卖点 / 介绍 / 标签 / 旁白音色），不用「是否点过按钮」
  const hasMetadata = !!(
    (project as any).selling_points || (project as any).intro || (project as any).description
    || (project.tags && String(project.tags).trim()) || (project as any).narrator_voice_id
  );

  const generateMetadata = async () => {
    setErr(null);
    setGeneratingMetadata(true);
    try {
      await api.projectGenerateMetadata(project.project_id);
      await onReload();
    } catch (e: any) {
      setErr(`AI 生成失败: ${e?.message || e}`);
    } finally {
      setGeneratingMetadata(false);
    }
  };

  const doDelete = async () => {
    if (!window.confirm(`确认删除项目「${project.name}」及其所有已构建内容吗？源文件、识别结果，以及本地和对象存储中的 MP3、LRC、ZIP、预告片、时间轴都会删除，操作不可恢复。`)) return;
    setDeleting(true);
    try {
      await api.projectDelete(project.project_id);
      window.location.hash = '#/audiobooks';
    } catch (e: any) {
      setErr(`删除失败: ${e?.message || e}`);
    } finally {
      setDeleting(false);
    }
  };

  return (
    <div className="space-y-4">
      <div className="glass-panel p-5 sm:p-6 space-y-5 relative overflow-hidden">
        <h3 className="font-semibold text-ink-800 flex items-center gap-2 relative">
          <div className="w-8 h-8 rounded-md grid place-items-center bg-accent-teal/20 text-accent-teal">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1 0 2.83 2 2 0 0 1-2.83 0l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83 0 2 2 0 0 1 0-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 0-2.83 2 2 0 0 1 2.83 0l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 0 2 2 0 0 1 0 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>
          </div>
          项目设置
        </h3>

        <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg bg-brand-400/5 px-4 py-3">
          <p className="text-xs text-ink-600">书籍识别时自动生成分类、卖点、介绍、标签和旁白音色。已有书籍可在这里重新生成。</p>
          <button type="button" className="btn-secondary text-sm" onClick={generateMetadata}
            disabled={generatingMetadata || saving || project.chapters.length === 0}>
            {generatingMetadata ? 'AI 正在生成…' : (hasMetadata ? 'AI 重新生成并覆盖' : 'AI 生成书籍信息')}
          </button>
        </div>

        <div className="space-y-2 relative">
          <label className="block text-sm text-ink-700">项目名</label>
          <input
            type="text"
            className="input"
            value={name}
            onChange={e => setName(e.target.value)}
            maxLength={80}
          />
        </div>

        <div className="space-y-2 relative">
          <label className="block text-sm text-ink-700">书籍分类</label>
          <select className="w-full" value={bookCategory} onChange={e => setBookCategory(e.target.value)}>
            <option value="">未分类</option>
            <option value="男频">男频</option>
            <option value="女频">女频</option>
            <option value="文学">文学</option>
            <option value="非虚构">非虚构</option>
            <option value="其他">其他</option>
          </select>
          <p className="text-xs text-ink-500">识别时由 AI 判断；男频使用男声旁白，女频使用女声旁白。可手动调整。</p>
        </div>

        <div className="space-y-2 relative">
          <div className="flex items-center justify-between gap-3">
            <label className="block text-sm text-ink-700">卖点（喜马拉雅专辑要求 20 字以内）</label>
            <span className={`text-xs tabular-nums ${sellingPoints.length > 20 ? 'text-rose-400' : 'text-ink-500'}`}>
              {sellingPoints.length}/20
            </span>
          </div>
          <textarea className="textarea min-h-[60px]" value={sellingPoints}
            onChange={e => setSellingPoints(e.target.value.slice(0, 20))} maxLength={20}
            placeholder="一句不超过 20 字的话，例如：圣龙气运被夺，废龙逆天改命" />
        </div>

        <div className="space-y-2 relative">
          <label className="block text-sm text-ink-700">介绍</label>
          <textarea
            className="textarea min-h-[90px]"
            value={description}
            onChange={e => setDescription(e.target.value)}
            placeholder="前 150 字会在概览外显，建议重要信息前置"
            maxLength={5000}
          />
        </div>

        <div className="space-y-2 relative">
          <label className="block text-sm text-ink-700">标签（逗号分隔）</label>
          <input
            type="text"
            className="input"
            value={tagsInput}
            onChange={e => setTagsInput(e.target.value)}
            placeholder="例如：科幻, 长篇, 三体"
          />
        </div>

        <div className="space-y-2 relative">
          <label className="block text-sm text-ink-700">默认旁白音色</label>
          <select
            className="w-full"
            value={narratorVoice}
            onChange={e => setNarratorVoice(e.target.value)}
          >
            <option value="">按分类自动推荐</option>
            {voices.map(v => (
              <option key={v.id} value={v.id}>
                {v.name} ({v.gender})
              </option>
            ))}
          </select>
        </div>

        <div className="space-y-2 relative">
          <div className="flex items-center justify-between mb-1">
            <span className="text-sm text-ink-700">默认语速</span>
            <span className="chip-soft font-mono tabular-nums text-brand-300">
              {speed.toFixed(1)}x
            </span>
          </div>
          <div className="flex items-center gap-3">
            <span className="text-xs text-ink-500">0.5x</span>
            <div className="flex-1 relative">
              <input
                type="range"
                min={0.5}
                max={2.0}
                step={0.1}
                value={speed}
                onChange={e => setSpeed(parseFloat(e.target.value))}
                className="w-full h-2 rounded-full appearance-none cursor-pointer"
                style={{
                  background: `linear-gradient(90deg, rgb(var(--brand-500)) 0%, rgb(var(--brand-500)) ${((speed - 0.5) / 1.5) * 100}%, rgba(var(--color-white), 0.08) ${((speed - 0.5) / 1.5) * 100}%, rgba(var(--color-white), 0.08) 100%)`,
                }}
              />
            </div>
            <span className="text-xs text-ink-500">2.0x</span>
          </div>
        </div>

        {err && (
          <div className="rounded-lg border border-red-500/40 bg-red-500/10 px-4 py-3 text-sm text-red-200 relative">
            {err}
          </div>
        )}

        <div className="flex items-center gap-3 relative">
          <button className="btn-primary" disabled={saving} onClick={save}>
            {saving ? (
              <>
                <span className="inline-block w-4 h-4 border-2 border-ink-400/70 border-t-white rounded-full animate-spin" />
                保存中…
              </>
            ) : (
              <>
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z"/><polyline points="17 21 17 13 7 13 7 21"/></svg>
                保存
              </>
            )}
          </button>
          {savedTip && (
            <span className="text-xs text-emerald-400 flex items-center gap-1">
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="3" strokeLinecap="round" strokeLinejoin="round"><path d="M20 6 9 17l-5-5"/></svg>
              已保存
            </span>
          )}
        </div>
      </div>

      <div className="glass-panel !border-red-500/30 !bg-red-500/[0.04] space-y-3 relative overflow-hidden">
        <h3 className="font-semibold text-red-300 flex items-center gap-2 relative">
          <span className="inline-flex w-7 h-7 rounded-md items-center justify-center bg-red-500/20 text-red-300 shrink-0">
            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>
          </span>
          危险区
        </h3>
        <p className="text-sm text-ink-500 relative">
          删除项目会同时删除源文件、章节、角色音色配置、所有构建记录，以及本地和对象存储中的 MP3、LRC、ZIP、预告片、时间轴等产物，操作不可恢复。
        </p>
        <button className="btn-danger relative" onClick={doDelete} disabled={deleting}>
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M3 6h18"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6"/><path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>
          {deleting ? '删除中…' : '删除该项目'}
        </button>
      </div>
    </div>
  );
}
