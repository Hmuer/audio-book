'use client';

import { useCallback, useEffect, useState } from 'react';
import { api, errToLog } from '@/lib/api';
import { formatDateTime } from '@/lib/time';
import { audienceLabel } from '@/lib/inspiration';

/* ============================================================
   漫剧草稿 · 只读详情页（#/drama/:id）
   本期只做占位展示：标题 / logline / 题材 / 风格 / 集数 / 单集时长 /
   来源灵感链接；提示「漫剧生产功能建设中」（PS §5.4.2）
   ============================================================ */

function goto(hash: string) {
  if (typeof window !== 'undefined') window.location.hash = hash;
}
function errMsg(e: unknown): string {
  return String((errToLog(e) as any)?.message || e || '未知错误').replace(/^HTTP \d+:\s*/, '');
}

const PROTAGONIST_FIELDS: [string, string][] = [
  ['identity', '身份'], ['desire', '欲望'], ['obstacle', '阻碍'], ['golden_finger', '金手指'],
];

function asJson(v: any): Record<string, any> {
  if (v == null) return {};
  if (typeof v === 'object') return Array.isArray(v) ? {} : (v as Record<string, any>);
  if (typeof v === 'string') {
    const t = v.trim();
    if (!t) return {};
    try {
      const p = JSON.parse(t);
      return p && typeof p === 'object' && !Array.isArray(p) ? p : {};
    } catch { return {}; }
  }
  return {};
}

function Row({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex gap-3 py-1.5">
      <div className="text-[11px] text-ink-500 w-[84px] shrink-0 pt-0.5">{label}</div>
      <div className="text-[13px] text-ink-700 min-w-0 flex-1 break-words whitespace-pre-wrap leading-6">{children}</div>
    </div>
  );
}

export default function DramaDraftPage({ id }: { id: string }) {
  const [d, setD] = useState<Record<string, any> | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');

  const load = useCallback(async () => {
    setLoading(true); setError('');
    try {
      const item = await api.dramaGet(id);
      setD(item);
    } catch (e) {
      setError(errMsg(e));
    } finally { setLoading(false); }
  }, [id]);

  useEffect(() => { load(); }, [load]);

  if (loading) {
    return (
      <div className="space-y-5 max-w-3xl">
        <div className="skeleton h-9 w-40" />
        <div className="skeleton h-7 w-2/3" />
        <div className="glass-panel p-6 space-y-3">{[1, 2, 3, 4].map(i => <div key={i} className="skeleton h-5 w-full" />)}</div>
      </div>
    );
  }

  if (error || !d) {
    return (
      <div className="space-y-5">
        <div className="glass-panel p-10 text-center">
          <div className="text-[14px] text-ink-700 font-medium">漫剧草稿加载失败</div>
          <div className="text-[12px] text-ink-500 mt-1 break-words">{error || '草稿不存在或已被删除'}</div>
          <div className="mt-4 flex items-center justify-center gap-2">
            <button className="btn-ghost" onClick={load}>重试</button>
            <button className="btn-ghost" onClick={() => goto('#/inspiration')}>返回灵感库</button>
          </div>
        </div>
      </div>
    );
  }

  const protagonist = asJson(d.protagonist_json);
  const backHref = d.source_inspiration_id ? `#/inspiration/${d.source_inspiration_id}` : '#/inspiration';
  const durationSec = Number(d.duration_target_sec ?? 0);

  return (
    <div className="space-y-5 max-w-3xl animate-fade-in">
      {/* 顶部 */}
      <div>
        <button className="btn-ghost !py-1 !px-2.5 text-[12px]" onClick={() => goto(backHref)}>← 返回来源灵感</button>
        <div className="mt-3 flex items-center gap-2.5 flex-wrap min-w-0">
          <h1 className="headline-lg text-[20px] sm:text-[22px] break-words">{d.title || '(未命名漫剧草稿)'}</h1>
          <span className="chip" style={{ background: 'rgba(var(--status-muted-bg),0.12)', color: 'rgb(var(--status-muted-fg))' }}>
            <span className="badge-dot" style={{ backgroundColor: 'rgb(var(--status-muted-fg))' }} />
            {d.status === 'draft' ? '草稿' : (d.status || '草稿')}
          </span>
        </div>
        {d.logline && <p className="text-sm text-ink-500 mt-1.5 break-words">{d.logline}</p>}
      </div>

      {/* 建设中提示 */}
      <div className="glass-panel px-4 py-3 flex items-center gap-2.5 text-[13px]"
        style={{ background: 'rgba(var(--status-info-bg),0.06)', borderColor: 'rgba(var(--status-info-bg),0.35)' }}>
        <span className="badge-dot shrink-0" style={{ background: 'rgb(var(--status-info-dot))' }} />
        <span className="text-ink-700">漫剧生产功能建设中：本期仅保存草稿信息，分镜、出图与合成暂不可用。</span>
      </div>

      {/* 基本信息 */}
      <div className="glass-panel p-5 sm:p-6">
        <div className="text-[12.5px] font-semibold text-white mb-3">基本信息</div>
        <Row label="Logline">{d.logline}</Row>
        <Row label="受众">{audienceLabel(d.audience)}</Row>
        <Row label="题材">{d.genre_major || '—'}{d.genre_minor ? ` · ${d.genre_minor}` : ''}</Row>
        <Row label="主题">{d.theme}</Row>
        <Row label="前 3 秒钩子">{d.hook}</Row>
        <Row label="主角设定">
          {protagonist && Object.keys(protagonist).length > 0 ? (
            <span className="block space-y-0.5">
              {PROTAGONIST_FIELDS.map(([k, label]) => protagonist[k] ? (
                <span key={k} className="block"><span className="text-ink-500">{label}：</span>{String(protagonist[k])}</span>
              ) : null)}
              {Object.entries(protagonist)
                .filter(([k]) => !PROTAGONIST_FIELDS.some(([pk]) => pk === k))
                .map(([k, v]) => (
                  <span key={k} className="block"><span className="text-ink-500">{k}：</span>{String(v ?? '')}</span>
                ))}
            </span>
          ) : '—'}
        </Row>
      </div>

      {/* 制作规格 */}
      <div className="glass-panel p-5 sm:p-6">
        <div className="text-[12.5px] font-semibold text-white mb-3">制作规格</div>
        <Row label="视觉风格">{d.style || '2D国漫厚涂'}</Row>
        <Row label="目标集数">{d.episodes_target != null ? `${d.episodes_target} 集` : '—'}</Row>
        <Row label="单集时长">{durationSec > 0 ? `${durationSec} 秒（${(durationSec / 60).toFixed(1)} 分钟）` : '—'}</Row>
        <Row label="画幅">{d.aspect_ratio || '9:16'}</Row>
      </div>

      {/* 来源 */}
      <div className="glass-panel p-5 sm:p-6">
        <div className="text-[12.5px] font-semibold text-white mb-3">来源</div>
        <Row label="创建时间">{d.created_at ? formatDateTime(d.created_at) : '—'}</Row>
        <Row label="来源灵感">
          {d.source_inspiration_id != null ? (
            <a className="underline underline-offset-2" style={{ color: 'rgb(var(--brand-300))' }}
              href={`#/inspiration/${d.source_inspiration_id}`}>灵感 #{d.source_inspiration_id}</a>
          ) : '—'}
        </Row>
      </div>
    </div>
  );
}
