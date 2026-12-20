'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { useAuth } from '@/components/AuthContext';
import AppSidebar from '@/components/AppSidebar';
import ProjectListPage from '@/components/ProjectListPage';
import ProjectDetailPage from '@/components/ProjectDetailPage';
import VoiceLibraryPage from '@/components/VoiceLibraryPage';
import SettingsPage from '@/components/SettingsPage';
import DailyPage from '@/components/DailyPage';
import NovelPage from '@/components/NovelPage';
import InspirationPage from '@/components/InspirationPage';
import InspirationDetailPage from '@/components/InspirationDetailPage';
import DramaPage from '@/components/DramaPage';
import DramaWorkbenchPage from '@/components/DramaWorkbenchPage';
import LoginPage from '@/components/LoginPage';
import { api, errToLog, Voice, ProjectListItem, QueueSnapshot } from '@/lib/api';
import {
  COUNTS_FALLBACK_PAGE_SIZE, COUNTS_FALLBACK_WARN, COUNTS_TTL_MS, countsCapsules, countsFromList,
  countsFromStats, isStatsUnavailable, parseInspirationRoute, type InspirationCounts,
} from '@/lib/inspiration';
import { parseDramaRoute } from '@/lib/drama';
import { voiceProvider } from '@/lib/voiceUtils';

// ---- 新路由结构 ----
type Route =
  | { name: 'login' }
  | { name: 'ab-list' }                  // #/audiobooks         列表
  | { name: 'ab-detail'; id: string }    // #/audiobooks/:id     工作台
  | { name: 'voices' }                   // #/voices             音色库（系统级）
  | { name: 'daily-list' }               // #/daily              科技前沿日报列表
  | { name: 'daily-detail'; date: string } // #/daily/:date       日报详情
  | { name: 'settings' }                 // #/settings           设置
  | { name: 'novel-list' }               // #/novel              AI 小说创作列表
  | { name: 'novel-detail'; id: string } // #/novel/:id          小说创作工作台
  | { name: 'inspiration-list' }         // #/inspiration        灵感库（三 Tab）
  | { name: 'inspiration-detail'; id: string } // #/inspiration/:id 灵感详情
  | { name: 'demand-map' }               // #/demand-map         需求地图（候选空槽）
  | { name: 'drama-list' }              // #/drama              AI 漫剧作品库
  | { name: 'drama-workbench'; id: string; vol?: number; ep?: number; stage?: string; globalTab?: string } // #/drama/:id[/vol/:vol/ep/:idx[/:stage]] 或 /global/:tab
  | { name: 'unknown' };                 // fallback

// 旧路由 → 新路由重定向表
const LEGACY_REDIRECTS: Record<string, string> = {
  '/projects':         '/audiobooks',
  '/projects/':        '/audiobooks',
  '/projects/new':     '/audiobooks',
  '/audiobooks/voices': '/voices',
};

function parseHash(): { route: Route; path: string } {
  if (typeof window === 'undefined') return { route: { name: 'ab-list' }, path: '/audiobooks' };
  let h = window.location.hash.replace(/^#/, '');

  // 旧路由重定向
  if (LEGACY_REDIRECTS[h]) {
    window.location.hash = LEGACY_REDIRECTS[h];
    // 先按旧 hash 解析，让下一轮渲染用新值
    return { route: { name: 'ab-list' }, path: LEGACY_REDIRECTS[h] };
  }
  const mLegacyDetail = h.match(/^\/projects\/([^/]+)$/);
  if (mLegacyDetail && mLegacyDetail[1] !== 'new') {
    window.location.hash = `/audiobooks/${mLegacyDetail[1]}`;
    return { route: { name: 'ab-detail', id: mLegacyDetail[1] }, path: `/audiobooks/${mLegacyDetail[1]}` };
  }

  // 登录
  if (h === '/login') return { route: { name: 'login' }, path: '/login' };
  // 一级路由
  if (h === '' || h === '/' || h === '/audiobooks' || h === '/audiobooks/')
    return { route: { name: 'ab-list' }, path: '/audiobooks' };
  if (h === '/voices')            return { route: { name: 'voices' }, path: '/voices' };
  if (h === '/settings')          return { route: { name: 'settings' }, path: '/settings' };
  // 需求地图（候选空槽）：灵感决策链的入口，与既有页面互不影响
  if (h === '/demand-map' || h === '/demand-map/')
    return { route: { name: 'demand-map' }, path: '/demand-map' };
  // AI 小说创作：#/novel 列表 / #/novel/:id 工作台
  if (h === '/novel' || h === '/novel/') return { route: { name: 'novel-list' }, path: '/novel' };
  const mNovel = h.match(/^\/novel\/([^/]+)$/);
  if (mNovel) return { route: { name: 'novel-detail', id: decodeURIComponent(mNovel[1]) }, path: h };
  // 科技前沿日报：#/daily 列表 / #/daily/YYYY-MM-DD 详情
  if (h === '/daily' || h === '/daily/') return { route: { name: 'daily-list' }, path: '/daily' };
  const mDaily = h.match(/^\/daily\/([^/]+)$/);
  if (mDaily) {
    const date = decodeURIComponent(mDaily[1]);
    return { route: { name: 'daily-detail', date }, path: `/daily/${mDaily[1]}` };
  }
  // AI 漫剧：#/drama 作品库 / #/drama/:id 工作台
  const drama = parseDramaRoute(h);
  if (drama) return { route: drama as Route, path: drama.name === 'drama-list' ? '/drama' : h };
  // 灵感：#/inspiration 列表 / #/inspiration/:id 详情
  const insp = parseInspirationRoute(h);
  if (insp) return { route: insp as Route, path: insp.name === 'inspiration-list' ? '/inspiration' : h };
  // 详情
  const m = h.match(/^\/audiobooks\/([^/]+)$/);
  if (m) return { route: { name: 'ab-detail', id: decodeURIComponent(m[1]) }, path: h };

  return { route: { name: 'unknown' }, path: h };
}

export default function HomePage() {
  const { user, loading: authLoading } = useAuth();
  const [routeInfo, setRouteInfo] = useState(() => parseHash());
  const [voices, setVoices] = useState<Voice[]>([]);
  const [projects, setProjects] = useState<ProjectListItem[]>([]);
  const [novelJobs, setNovelJobs] = useState<any[]>([]);

  // hash 监听
  useEffect(() => {
    const sync = () => setRouteInfo(parseHash());
    sync();
    window.addEventListener('hashchange', sync);
    return () => window.removeEventListener('hashchange', sync);
  }, []);

  // 登录态变化跳转
  useEffect(() => {
    if (authLoading) return;
    if (!user && routeInfo.route.name !== 'login') {
      window.location.hash = '/login';
    } else if (user && routeInfo.route.name === 'login') {
      window.location.hash = '/audiobooks';
    }
  }, [user, authLoading, routeInfo.route.name]);

  // 拉音色
  useEffect(() => {
    if (!user) { setVoices([]); setProjects([]); return; }
    api.voices().then(setVoices).catch(e => console.error('voices 加载失败:', errToLog(e)));
    api.projectList().then(setProjects).catch(e => console.error('projects(header) 加载失败:', errToLog(e)));
  }, [user]);

  // 小说列表同步给顶栏状态胶囊
  useEffect(() => {
    if (!user) { setNovelJobs([]); return; }
    let alive = true;
    const loadNovel = () => api.novelList()
      .then(d => { if (alive) setNovelJobs(d.items || []); })
      .catch(e => console.error('novel(header) 加载失败:', errToLog(e)));
    loadNovel();
    const id = setInterval(loadNovel, 8000);
    return () => { alive = false; clearInterval(id); };
  }, [user]);

  // 灵感计数同步给顶栏状态胶囊（总数 / 待评估 / 已采用）
  // W278：改用 stats 接口，不再拉列表来数；404/405（后端未上线）退回列表前 100 条并 warn；
  // 其它失败显示「—」+ title，不让顶栏悄悄消失。
  // 去重 / 节流：同一时刻只有一个在途请求；30 秒内重复导航不再打接口；app:inspiration-refreshed 事件强制刷新。
  const [inspCounts, setInspCounts] = useState<InspirationCounts | null>(null);
  const [inspCountsFailed, setInspCountsFailed] = useState(false);
  const countsRef = useRef<{ at: number; inflight: Promise<void> | null; queued: boolean }>(
    { at: 0, inflight: null, queued: false },
  );

  const loadInspCounts = useCallback((force = false) => {
    const st = countsRef.current;
    if (st.inflight) {
      // 在途：复用同一个请求；若是事件强制刷新，排一次后续刷新，不丢这次变更
      if (force) st.queued = true;
      return st.inflight;
    }
    if (!force && st.at && Date.now() - st.at < COUNTS_TTL_MS) return;
    const run = async (): Promise<boolean> => {
      try {
        setInspCounts(countsFromStats(await api.inspirationStats()));
        setInspCountsFailed(false);
        return true;
      } catch (e) {
        if (!isStatsUnavailable((e as any)?.status, (e as any)?.body)) {
          setInspCountsFailed(true);
          console.error('inspiration(header) 计数加载失败:', errToLog(e));
          return false;
        }
        console.warn(COUNTS_FALLBACK_WARN);
        try {
          const d = await api.inspirationList({ page: 1, page_size: COUNTS_FALLBACK_PAGE_SIZE });
          setInspCounts(countsFromList(d));
          setInspCountsFailed(false);
          return true;
        } catch (e2) {
          setInspCountsFailed(true);
          console.error('inspiration(header) 计数加载失败:', errToLog(e2));
          return false;
        }
      }
    };
    const p = run()
      .then(ok => { st.at = ok ? Date.now() : 0; })   // 失败不节流：下次导航就重试
      .finally(() => {
        st.inflight = null;
        if (st.queued) { st.queued = false; loadInspCounts(true); }
      });
    st.inflight = p;
    return p;
  }, []);

  useEffect(() => {
    const r = routeInfo.route;
    const onInspRoute = r.name === 'inspiration-list' || r.name === 'inspiration-detail';
    if (!user) { countsRef.current.at = 0; return; }   // 换人登录后必须重新取
    if (!onInspRoute) return;
    loadInspCounts();
    const onRefreshed = () => { loadInspCounts(true); };
    window.addEventListener('app:inspiration-refreshed', onRefreshed);
    return () => window.removeEventListener('app:inspiration-refreshed', onRefreshed);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [user, routeInfo.route.name, loadInspCounts]);

  // 漫剧计数同步给顶栏状态胶囊（作品 / 进行中 / 已合成）
  // W279：失败时胶囊显示「—」+ title，不再让顶栏悄悄消失
  const [dramaCounts, setDramaCounts] = useState<{ total: number; running: number; done: number } | null>(null);
  const [dramaCountsFailed, setDramaCountsFailed] = useState(false);
  useEffect(() => {
    const r = routeInfo.route;
    const onDramaRoute = r.name === 'drama-list' || r.name === 'drama-workbench';
    if (!user || !onDramaRoute) return;
    let alive = true;
    // 后端列表上限 100；漫剧项目增速慢，远期若要准确总数需改后端 stats 接口
    const loadDrama = () => api.dramaList({ page: 1, page_size: 100 })
      .then(d => {
        if (!alive) return;
        const items = d.items || [];
        setDramaCounts({
          total: Number(d.total ?? items.length),
          running: items.filter(p => p.status === 'in_production' || p.status === 'blocked').length,
          done: items.filter(p => p.status === 'ready' || p.status === 'exported').length,
        });
        setDramaCountsFailed(false);
      })
      .catch(e => {
        if (!alive) return;
        setDramaCountsFailed(true);
        console.error('drama(header) 计数加载失败:', errToLog(e));
      });
    loadDrama();
    window.addEventListener('app:drama-refreshed', loadDrama);
    return () => {
      alive = false;
      window.removeEventListener('app:drama-refreshed', loadDrama);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [user, routeInfo.route.name]);

  // 自定义事件：ProjectListPage 刷新项目时，通知 header 同步
  useEffect(() => {
    const onRefresh = (e: Event) => {
      const ce = e as CustomEvent<ProjectListItem[]>;
      if (ce.detail && Array.isArray(ce.detail)) setProjects(ce.detail);
      else api.projectList().then(setProjects).catch(() => {});
    };
    window.addEventListener('app:projects-refreshed', onRefresh as EventListener);
    return () => window.removeEventListener('app:projects-refreshed', onRefresh as EventListener);
  }, []);

  // 设置页切换激活 TTS 后重拉音色列表
  useEffect(() => {
    const onVoicesRefresh = () => {
      api.voices().then(setVoices).catch(e => console.error('voices 重拉失败:', errToLog(e)));
    };
    window.addEventListener('app:voices-refreshed', onVoicesRefresh);
    return () => window.removeEventListener('app:voices-refreshed', onVoicesRefresh);
  }, []);

  if (authLoading) {
    return (
      <div className="min-h-[60vh] grid place-items-center text-ink-500">
        <div className="text-center">
          <div className="inline-block w-8 h-8 border-2 border-ink-400/70 border-t-brand-500 rounded-full animate-spin mb-3" />
          <div className="text-sm">加载中…</div>
        </div>
      </div>
    );
  }

  if (!user) return <LoginPage />;

  const R = routeInfo.route;

  // 灵感顶栏胶囊（三个计数 + title；失败时显示「—」并说明原因）
  const inspCapsules = (R.name === 'inspiration-list' || R.name === 'inspiration-detail')
    ? countsCapsules(inspCounts, inspCountsFailed)
    : null;
  // 漫剧顶栏胶囊（同一套：失败显示「—」+ title）
  const dramaCapsules = (R.name === 'drama-list' || R.name === 'drama-workbench')
    ? countsCapsules(
        dramaCounts
          ? { total: dramaCounts.total, fresh: dramaCounts.running, adopted: dramaCounts.done, duplicates: null, source: 'list' }
          : null,
        dramaCountsFailed,
        {
          labels: ['作品', '进行中', '已合成'],
          failedTitle: '漫剧计数加载失败，可刷新页面重试',
          loadingTitle: '漫剧计数加载中',
          tail: ' · 按前 100 条统计',
        },
      )
    : null;
  const statusTitle = inspCapsules?.title ?? dramaCapsules?.title;

  // 顶栏状态胶囊（Edtech：实时资源计数 · 收敛字距）
  const statusCapsules = (() => {
    if (R.name === 'ab-list' || R.name === 'ab-detail') {
      const total = projects.length;
      // 与列表页 isRunning 保持一致：识别中 / 合成中 / 导入中
      const running = projects.filter(p =>
        p.status === 'preparing' || p.status === 'synthesizing' || p.status === 'importing'
      ).length;
      // 已完成 = 合成完成（done / success），"部分成功"单列不计入
      const done = projects.filter(p => p.status === 'done' || p.status === 'success').length;
      return [
        { label: '项目',   value: String(total).padStart(2, '0'), tone: 'brand' as const },
        ...(total > 0 ? [
          { label: '进行中', value: String(running).padStart(2, '0'), tone: 'cold' as const },
          { label: '已完成', value: String(done).padStart(2, '0'),    tone: 'ok' as const },
        ] : []),
      ];
    }
    if (R.name === 'novel-list' || R.name === 'novel-detail') {
      const isDone = (j: any) => {
        const target = Number(j.target_chapters || 0);
        return j.status === 'ready' || j.status === 'published' ||
          (target > 0 && Number(j.chapter_count || 0) >= target && Number(j.final_count || 0) >= target);
      };
      const total = novelJobs.length;
      const done = novelJobs.filter(isDone).length;
      const failed = novelJobs.filter(j => ['failed', 'blocked', 'cancelled'].includes(j.status)).length;
      const running = Math.max(0, total - done - failed);
      return [
        { label: '作品',   value: String(total).padStart(2, '0'), tone: 'brand' as const },
        ...(total > 0 ? [
          { label: '进行中', value: String(running).padStart(2, '0'), tone: 'cold' as const },
          { label: '已完成', value: String(done).padStart(2, '0'),     tone: 'ok' as const },
        ] : []),
      ];
    }
    if (R.name === 'inspiration-list' || R.name === 'inspiration-detail') {
      return inspCapsules!.chips;
    }
    if (R.name === 'drama-list' || R.name === 'drama-workbench') {
      return dramaCapsules!.chips;
    }
    if (R.name === 'voices') {
      const activeProvider = voices[0] ? voiceProvider(voices[0]) : null;
      return [
        { label: '音色',   value: String(voices.length).padStart(2, '0'), tone: 'brand' as const },
        ...(activeProvider ? [{ label: activeProvider === 'minimax' ? 'MiniMax' : '豆包',
          value: String(voices.length).padStart(2, '0'), tone: 'cold' as const }] : []),
      ];
    }
    return [
      { label: '版本', value: 'v0.1', tone: 'cold' as const },
    ];
  })();

  return (
    <div className="flex min-h-screen">
      {/* 左侧全局侧栏 */}
      <AppSidebar currentPath={routeInfo.path} />

      {/* 右侧主内容 */}
      <div className="flex-1 min-w-0 flex flex-col">
        {/* 顶部状态条：面包屑 + 状态胶囊（Edtech 参考） */}
        <header className="h-12 shrink-0 border-b border-ink-300/70 px-5 lg:px-7 flex items-center justify-between bg-ink-50">
          <div className="flex items-center gap-3 min-w-0">
            {/* 面包屑（收敛字距） */}
            <div className="text-[11px] font-semibold text-ink-500">
              {R.name === 'ab-list' && '有声书 · 我的作品库'}
              {R.name === 'ab-detail' && '有声书 · 工作台'}
              {R.name === 'voices' && '系统 · 音色库'}
              {R.name === 'daily-list' && '日报 · 科技前沿日报'}
              {R.name === 'daily-detail' && '日报 · 当日详情'}
              {R.name === 'settings' && '系统 · 设置'}
              {R.name === 'novel-list' && 'AI 小说创作 · 我的作品库'}
              {R.name === 'novel-detail' && 'AI 小说创作 · 工作台'}
              {R.name === 'inspiration-list' && '灵感 · 灵感库'}
              {R.name === 'inspiration-detail' && '灵感 · 灵感详情'}
              {R.name === 'demand-map' && '灵感 · 需求地图'}
              {R.name === 'drama-list' && 'AI漫剧 · 我的作品库'}
              {R.name === 'drama-workbench' && 'AI漫剧 · 工作台'}
            </div>
            {/* 状态胶囊组 */}
            <div className="hidden sm:flex items-center gap-1.5 pl-3 ml-1 border-l border-ink-300/60"
              title={statusTitle}>
              {statusCapsules.map((c, i) => (
                <StatusCapsule key={i} {...c} />
              ))}
            </div>
          </div>
          {/* 右上角：任务队列 · 谷时/峰时 · 日期 · 时间（时间最右） */}
          <div className="flex items-center gap-3 shrink-0">
            <QueueIndicator />
            <BeijingTimeBar />
          </div>
        </header>

        {/* 主内容 —— 统一右侧、底部边距：画布画布 */}
        <main
          className="flex-1 min-w-0 p-5 lg:p-7 pb-14 lg:pb-20 animate-fade-in"
          key={R.name === 'demand-map' ? '/inspiration' : routeInfo.path}
        >
          {R.name === 'ab-list' && <ProjectListPage />}
          {R.name === 'ab-detail' && <ProjectDetailPage projectId={R.id} voices={voices} />}
          {R.name === 'voices' && <VoiceLibraryPage voices={voices} />}
          {R.name === 'daily-list' && <DailyPage />}
          {R.name === 'daily-detail' && <DailyPage date={R.date} />}
          {R.name === 'settings' && <SettingsPage />}
          {R.name === 'novel-list' && <NovelPage />}
          {R.name === 'novel-detail' && <NovelPage jobId={R.id} />}
          {/* W387：#/demand-map 旧地址落到灵感页并选中「需求地图」标签。
              两个路由必须渲染在同一个 JSX 槽位（同一元素类型），否则切换时 React 会重挂载、丢失已选标签。 */}
          {(R.name === 'inspiration-list' || R.name === 'demand-map')
            && <InspirationPage initialTab={R.name === 'demand-map' ? 'demand-map' : undefined} />}
          {R.name === 'inspiration-detail' && <InspirationDetailPage id={R.id} />}
          {R.name === 'drama-list' && <DramaPage />}
          {R.name === 'drama-workbench' && (
            <DramaWorkbenchPage id={R.id} vol={R.vol} ep={R.ep} stage={R.stage} globalTab={R.globalTab} />
          )}
          {R.name === 'unknown' && (
            <PlaceholderPage title="页面不存在" desc="该路由暂未实现" iconName="unknown" actionHref="#/audiobooks" actionLabel="返回有声书列表" />
          )}
        </main>
      </div>
    </div>
  );
}

// ---- 右上角：任务队列（识别/构建各自串行）----
function QueueIndicator() {
  const [snap, setSnap] = useState<QueueSnapshot | null>(null);

  useEffect(() => {
    let alive = true;
    const load = async () => {
      try {
        const d = await api.queueList();
        if (alive) setSnap(d);
      } catch {
        /* 队列接口失败不打扰主流程 */
      }
    };
    load();
    const id = setInterval(load, 5000);
    return () => { alive = false; clearInterval(id); };
  }, []);

  if (!snap) return null;
  const c = snap.counts;
  const total = c.prepare_queued + c.build_queued;
  if (total === 0) return null;
  const parts: string[] = [];
  if (c.prepare_queued) parts.push(`识别 ${c.prepare_queued}`);
  if (c.build_queued) parts.push(`构建 ${c.build_queued}`);
  const queued = snap.items.filter(i => i.status === 'queued');

  return (
    <span className="group relative inline-flex items-center gap-1.5 cursor-help">
      <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" className="text-ink-500">
        <line x1="8" y1="6" x2="21" y2="6" /><line x1="8" y1="12" x2="21" y2="12" /><line x1="8" y1="18" x2="21" y2="18" />
        <line x1="3" y1="6" x2="3.01" y2="6" /><line x1="3" y1="12" x2="3.01" y2="12" /><line x1="3" y1="18" x2="3.01" y2="18" />
      </svg>
      <span className="text-[11px] font-medium text-ink-600">排队 {parts.join(' · ')}</span>
      <span className="pointer-events-none absolute right-0 top-full z-[100] mt-2 hidden w-64 group-hover:block">
        <span className="block rounded-lg border p-3 shadow-xl text-left"
          style={{ background: 'rgb(var(--ink-100))', borderColor: 'rgb(var(--ink-300))' }}>
          <span className="block text-[11px] font-semibold text-ink-700 mb-1.5">
            任务队列（识别 / 构建各自 1 并发）
          </span>
          {queued.map(it => (
            <span key={it.id} className="block text-[11px] text-ink-600 leading-relaxed">
              {it.kind === 'prepare' ? '识别' : '构建'} · {it.project_name}（第 {it.position} 位）
            </span>
          ))}
          <span className="block pt-1 text-[11px] text-ink-500">前面的任务完成后会自动开始。</span>
        </span>
      </span>
    </span>
  );
}

// ---- 右上角：北京实时时间 + 日期 + 谷时/峰时 ----
// 峰时规则：工作日 09:00–12:00、14:00–18:00（北京时间），其余为谷时。
// 依据 opencode-go「峰时 UTC 01–04 / 06–10 工作日用量 ×2」换算（UTC+8）。
function beijingNowParts(d: Date): { date: string; time: string; peak: boolean } {
  const b = new Date(d.getTime() + 8 * 3600_000);
  const pad = (n: number) => String(n).padStart(2, '0');
  const hh = b.getUTCHours();
  const wd = '日一二三四五六'[b.getUTCDay()];
  return {
    date: `${b.getUTCFullYear()}-${pad(b.getUTCMonth() + 1)}-${pad(b.getUTCDate())} 周${wd}`,
    time: `${pad(hh)}:${pad(b.getUTCMinutes())}:${pad(b.getUTCSeconds())}`,
    peak: b.getUTCDay() >= 1 && b.getUTCDay() <= 5
      && ((hh >= 9 && hh < 12) || (hh >= 14 && hh < 18)),
  };
}

// 距下一次「峰→谷」或「谷→峰」切换的秒数（北京时间）。
// 峰时：工作日 09–12、14–18；谷时：其余（含周末全天）。
function beijingCountdown(d: Date): { seconds: number; nextLabel: '峰时' | '谷时' } {
  const b = new Date(d.getTime() + 8 * 3600_000);
  const day = b.getUTCDay(); // 0=周日
  const cur = b.getUTCHours() * 3600 + b.getUTCMinutes() * 60 + b.getUTCSeconds();
  const weekday = day >= 1 && day <= 5;
  const inPeak = weekday && ((cur >= 9 * 3600 && cur < 12 * 3600) || (cur >= 14 * 3600 && cur < 18 * 3600));
  if (inPeak) {
    const end = cur < 12 * 3600 ? 12 * 3600 : 18 * 3600;
    return { seconds: end - cur, nextLabel: '谷时' };
  }
  if (weekday && cur < 9 * 3600) return { seconds: 9 * 3600 - cur, nextLabel: '峰时' };
  if (weekday && cur >= 12 * 3600 && cur < 14 * 3600) return { seconds: 14 * 3600 - cur, nextLabel: '峰时' };
  // 其余：下一个工作日 09:00（跳过周末）
  let add = weekday && cur >= 18 * 3600 ? 1 : 0;
  if (day === 0) add = 1;
  else if (day === 6) add = 2;
  while (true) {
    const nd = (day + add) % 7;
    if (nd >= 1 && nd <= 5) break;
    add += 1;
  }
  return { seconds: add * 86400 + 9 * 3600 - cur, nextLabel: '峰时' };
}

function fmtCountdown(sec: number): string {
  const s = Math.max(0, Math.floor(sec));
  const pad = (n: number) => String(n).padStart(2, '0');
  const days = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  const ss = s % 60;
  return days > 0 ? `${days}天${pad(h)}:${pad(m)}:${pad(ss)}` : `${pad(h)}:${pad(m)}:${pad(ss)}`;
}

function BeijingTimeBar() {
  const [now, setNow] = useState<Date | null>(null);

  useEffect(() => {
    const tick = () => setNow(new Date());
    tick();
    const id = setInterval(tick, 1000);
    return () => clearInterval(id);
  }, []);

  // 首帧（静态导出 SSR/水合）先占位，挂载后再走真实时间，避免水合不一致
  if (!now) {
    return (
      <div className="flex items-center gap-3 shrink-0 opacity-60">
        <span className="text-[11px] text-ink-500">谷时/峰时</span>
        <span className="text-[11px] text-ink-500 tabular-nums">距--:--:--</span>
        <span className="hidden sm:inline text-ink-300/80 select-none">|</span>
        <span className="text-[11px] text-ink-500 tabular-nums">----/--/--</span>
        <span className="text-[11px] text-ink-700 tabular-nums">--:--:--</span>
      </div>
    );
  }

  const { date, time, peak } = beijingNowParts(now);
  const cd = beijingCountdown(now);
  const fg = peak ? 'rgb(var(--status-error-fg))' : 'rgb(var(--status-success-fg))';

  return (
    <div className="flex items-center gap-3 shrink-0">
      <span className="group relative inline-flex items-center gap-1.5 cursor-help">
        <span className="w-1.5 h-1.5 rounded-full" style={{ background: fg }} />
        <span className="text-[11px] font-semibold" style={{ color: fg }}>
          {peak ? '峰时' : '谷时'}
        </span>
        <span className="text-[11px] text-ink-500 tabular-nums" title={`距离下一次切换到${cd.nextLabel}`}>
          距{cd.nextLabel} {fmtCountdown(cd.seconds)}
        </span>
        <span className="pointer-events-none absolute right-0 top-full z-[100] mt-2 hidden w-72 group-hover:block">
          <span
            className="block rounded-lg border p-3 shadow-xl text-left"
            style={{ background: 'rgb(var(--ink-100))', borderColor: 'rgb(var(--ink-300))' }}
          >
            <span className="block text-[11px] font-semibold text-ink-700 mb-1.5">
              模型调用时段（北京时间 UTC+8）
            </span>
            <span className="block text-[11px] leading-relaxed text-ink-600">
              <span className="block">
                <span className="font-semibold" style={{ color: 'rgb(var(--status-success-fg))' }}>谷时</span>
                ：工作日 18:00–次日 09:00、12:00–14:00，及周末全天
              </span>
              <span className="block">
                <span className="font-semibold" style={{ color: 'rgb(var(--status-error-fg))' }}>峰时</span>
                ：工作日 09:00–12:00、14:00–18:00
              </span>
              <span className="block pt-1 text-ink-500">
                依据 opencode-go 峰时用量 ×2；DeepSeek 官方错峰折扣以官网为准。
              </span>
            </span>
          </span>
        </span>
      </span>
      <span className="hidden sm:inline text-ink-300/80 select-none">|</span>
      <span className="hidden sm:inline text-[11px] text-ink-500 tabular-nums" title="北京时间 UTC+8">{date}</span>
      <span className="text-[11px] font-medium text-ink-700 tabular-nums" title="北京时间 UTC+8">{time}</span>
    </div>
  );
}

// ---- 状态胶囊（Edtech Header KPI · 收敛字距 · 冷灰系）----
function StatusCapsule({
  label, value, tone,
}: {
  label: string;
  value: string;
  tone: 'brand' | 'amber' | 'cold' | 'ok';
}) {
  const palette = {
    brand: { fg: 'rgb(var(--brand-400))',  bg: 'rgb(var(--ink-200))',       border: 'rgb(var(--ink-300))' },
    amber: { fg: 'rgb(var(--accent-amber))',bg: 'rgb(var(--ink-200))',      border: 'rgb(var(--ink-300))' },
    cold:  { fg: 'rgb(var(--ink-600))',    bg: 'rgb(var(--ink-200))',       border: 'rgb(var(--ink-300))' },
    ok:    { fg: 'rgb(var(--status-success-fg))', bg: 'rgb(var(--ink-200))', border: 'rgb(var(--ink-300))' },
  }[tone];
  return (
    <div
      className="inline-flex items-center gap-2 h-6 px-2.5 border"
      style={{
        borderRadius: 'var(--radius-xs)',
        background: palette.bg,
        borderColor: palette.border,
      }}
    >
      <span className="text-[11px] font-medium" style={{ color: palette.fg }}>
        {label}
      </span>
      <span
        className="text-[12px] font-semibold tabular-nums text-ink-700"
      >{value}</span>
    </div>
  );
}

// ---- 占位页（音色库 / 设置）----
function PlaceholderPage({
  title, desc, iconName, actionHref, actionLabel,
}: { title: string; desc: string; iconName: 'mic' | 'unknown'; actionHref?: string; actionLabel?: string }) {
  const common = {
    width: 44, height: 44, viewBox: '0 0 24 24', fill: 'none',
    stroke: 'rgb(var(--ink-500))', strokeWidth: 1.6,
    strokeLinecap: 'round' as const, strokeLinejoin: 'round' as const,
  };
  return (
    <div className="h-full grid place-items-center py-20">
      <div className="text-center">
        <div className="mx-auto w-16 h-16 grid place-items-center mb-4" style={{
          background: 'rgb(var(--ink-100))',
          borderRadius: 'var(--radius-md)',
          border: '1px solid rgb(var(--ink-300))',
        }}>
          {iconName === 'mic'
            ? <svg {...common}><rect x="9" y="3" width="6" height="12" rx="3"/><path d="M5 11a7 7 0 0014 0"/><path d="M12 18v3"/></svg>
            : <svg {...common}><circle cx="12" cy="12" r="10"/><path d="M9.09 9a3 3 0 015.83 1c0 2-3 3-3 3"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>
          }
        </div>
        <h2 className="text-xl font-semibold mb-1 text-white">{title}</h2>
        <p className="text-sm text-ink-500 mb-6">{desc}</p>
        {actionHref && actionLabel && (
          <a href={actionHref} className="btn-primary inline-flex justify-center">
            {actionLabel}
          </a>
        )}
      </div>
    </div>
  );
}
