'use client';

import { useEffect, useMemo, useState } from 'react';
import { createPortal } from 'react-dom';
import { api, type DramaProject, type DramaVoiceOption, type InspirationListItem } from '@/lib/api';
import { genresForAudience, subsOf, NOVEL_GENRES, type Audience } from '@/lib/novelGenres';
import { creationDurationFromPayload, dramaErrInfo, durationRisk, stashCreationResult } from '@/lib/drama';
import { mergeLedgerEntries, normalizeNameSlots, prefillSafeText, type LedgerMap } from '@/lib/placeholder';

/* ============================================================
   新建漫剧项目弹窗（PS §5.2）
   三种来源：灵感导入 / 手动新建 / 粘贴原著
   弹窗必须 portal 挂 body（design-language §3.7 硬规则）
   ============================================================ */

const STYLES = ['2D国漫厚涂', '3D写实', '水彩绘本', '赛璐璐平涂'] as const;
const STYLE_CUSTOM = '自定义';
const SCRIPT_TEXT_MAX = 50000;

type SourceType = 'manual' | 'inspiration' | 'paste';

type Props = {
  open: boolean;
  onClose: () => void;
  /** 创建成功（含幂等复用的原项目）后回调 */
  onCreated: (project: DramaProject, idempotent?: boolean) => void;
  push: (type: 'success' | 'error' | 'info', title: string, desc?: string) => void;
};

export default function CreateDramaDialog({ open, onClose, onCreated, push }: Props) {
  // ---- 来源 ----
  const [source, setSource] = useState<SourceType>('manual');
  const [inspId, setInspId] = useState<string>('');
  const [inspList, setInspList] = useState<InspirationListItem[]>([]);
  const [inspLoading, setInspLoading] = useState(false);
  const [inspError, setInspError] = useState('');

  // ---- 表单 ----
  const [title, setTitle] = useState('');
  const [logline, setLogline] = useState('');
  const [audience, setAudience] = useState<Audience>('male');
  const [genre, setGenre] = useState(genresForAudience('male')[0].name);
  const [subgenre, setSubgenre] = useState(genresForAudience('male')[0].subs[0]);
  const [theme, setTheme] = useState('');
  const [style, setStyle] = useState<string>(STYLES[0]);
  const [customStyle, setCustomStyle] = useState('');
  const [episodesTarget, setEpisodesTarget] = useState(10);
  const [durationSec, setDurationSec] = useState(90);
  const [aspectRatio, setAspectRatio] = useState<'9:16' | '16:9'>('9:16');
  const [scriptText, setScriptText] = useState('');
  // 旁白音色（speaker=0 的台词用）。接口为空/失败时降级为「使用默认音色」，不阻塞提交
  const [voices, setVoices] = useState<DramaVoiceOption[]>([]);
  const [voicesLoading, setVoicesLoading] = useState(false);
  const [voicesUnavailable, setVoicesUnavailable] = useState(false);
  const [narratorVoiceId, setNarratorVoiceId] = useState('');

  const [busy, setBusy] = useState(false);
  const [aiBusy, setAiBusy] = useState(false);
  const [error, setError] = useState('');

  const options = useMemo(() => genresForAudience(audience), [audience]);
  const subs = subsOf(genre);
  const finalStyle = style === STYLE_CUSTOM ? (customStyle.trim() || STYLES[0]) : style;
  // 单集时长风险提示：非阻断，只如实告知后果（后端按用户填的值建，不封顶）
  const durRisk = durationRisk(durationSec);

  // 打开时重置为默认态并按需拉最近灵感
  useEffect(() => {
    if (!open) return;
    setError('');
    setBusy(false);
    setAiBusy(false);
    setInspError('');
    setInspId('');
    setInspLoading(true);
    api.inspirationList({ page: 1, page_size: 20 })
      .then(d => setInspList(d.items || []))
      .catch(e => setInspError(dramaErrInfo(e).detail || '灵感列表加载失败'))
      .finally(() => setInspLoading(false));

    // 旁白音色：默认选第一个；接口为空或失败 → 降级提示，表单仍可提交（后端有兜底）
    setVoicesLoading(true);
    setVoicesUnavailable(false);
    setNarratorVoiceId('');
    api.dramaVoices()
      .then(list => {
        setVoices(list);
        if (list.length > 0) setNarratorVoiceId(list[0].id);
        else setVoicesUnavailable(true);
      })
      .catch(() => { setVoices([]); setVoicesUnavailable(true); })
      .finally(() => setVoicesLoading(false));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  // ESC 关闭（busy 时不关）
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape' && !busy && !aiBusy) onClose(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, busy, aiBusy, onClose]);

  const pickAudience = (next: Audience) => {
    setAudience(next);
    const first = genresForAudience(next)[0];
    setGenre(first.name);
    setSubgenre(first.subs[0]);
  };
  const pickGenre = (name: string) => {
    const hit = NOVEL_GENRES.find(g => g.name === name);
    if (!hit) return;
    setGenre(hit.name);
    setSubgenre(hit.subs[0]);
  };

  /** 选定灵感：带入公共字段（§5.2 来源一） */
  const applyInspiration = async (raw: string) => {
    setInspId(raw);
    setError('');
    const id = Number(raw);
    if (!raw || !Number.isFinite(id)) return;
    try {
      const d = await api.inspirationGet(id);
      if (d) {
        // W400：占位符预填走同一渲染器（已解析→实名；未解析→语义标签，绝不留 {{...}}）
        // 旧条目 name_slots=null 不读台账、不改写；台账失败按全部未解析回退。
        const slots = normalizeNameSlots(d.name_slots);
        let ledger: LedgerMap = {};
        let ledgerFailed = false;
        if (slots) {
          try {
            const lr = await api.namingLedger('inspiration', id);
            ledger = mergeLedgerEntries(lr?.items);
          } catch {
            ledger = {};
            ledgerFailed = true;
          }
        }
        const safe = (v: unknown) => prefillSafeText(v, slots, ledger);
        setTitle(String(safe(d.title) || ''));
        setLogline(String(safe(d.logline) || ''));
        const aud: Audience = d.audience === 'female' ? 'female' : 'male';
        setAudience(aud);
        const g = NOVEL_GENRES.find(x => x.name === d.genre_major);
        if (g) { setGenre(g.name); setSubgenre(g.subs.includes(d.genre_minor) ? d.genre_minor : g.subs[0]); }
        setTheme(String(safe(d.theme) || ''));
        const dp = typeof d.drama_payload_json === 'string'
          ? (() => { try { return JSON.parse(d.drama_payload_json); } catch { return {}; } })()
          : (d.drama_payload_json || {});
        if (dp.style) setStyle(String(safe(dp.style)));
        if (Number(dp.episodes_target) > 0) setEpisodesTarget(Number(dp.episodes_target));
        // 画幅不采用推断值：产品形态固定竖屏 9:16（否则表单显示 16:9、成片却是竖屏）
        setAspectRatio('9:16');
        // 时长按创建规则预填（默认 120、封顶 120、下限 30），用户仍可手动改大
        setDurationSec(creationDurationFromPayload(dp.duration_target_sec));
        push('info', `已带入灵感 #${id}`,
          `画幅固定 9:16、单集默认 120 秒，可继续修改后创建${ledgerFailed ? '；名字台账读取失败，未命名处已显示语义标签' : ''}`);
      }
    } catch (e) {
      setError(`灵感 #${id} 读取失败：${dramaErrInfo(e).detail}`);
    }
  };

  const optimizeTheme = async () => {
    if (!theme.trim()) { setError('请先填写主题，AI 需要基于你的原始想法优化。'); return; }
    setAiBusy(true); setError('');
    try {
      const r = await api.novelOptimizeTheme({
        theme, suggestion: '', notes: '', genre, subgenre, audience,
        words_per_chapter: 2500, target_chapters: episodesTarget,
      });
      if (r?.optimized_theme) {
        setTheme(String(r.optimized_theme).slice(0, 8000));
        const kw = Array.isArray(r?.key_elements) ? `关键词：${r.key_elements.join('、')}` : '';
        push('success', '主题已优化', kw || undefined);
      }
    } catch (e) {
      setError(`AI 优化失败：${dramaErrInfo(e).detail}`);
    } finally { setAiBusy(false); }
  };

  const submit = async () => {
    setError('');
    if (!title.trim()) { setError('请填写标题。'); return; }
    if (!theme.trim()) { setError('请填写主题。'); return; }
    if (source === 'inspiration' && !Number.isFinite(Number(inspId))) {
      setError('请选择或填写要导入的灵感。'); return;
    }
    if (scriptText.length > SCRIPT_TEXT_MAX) {
      setError(`原著文本上限 ${SCRIPT_TEXT_MAX.toLocaleString()} 字，当前 ${scriptText.length.toLocaleString()} 字。`); return;
    }
    const epT = Math.round(Number(episodesTarget));
    if (!Number.isFinite(epT) || epT < 1 || epT > 100) { setError('目标集数需在 1–100 之间。'); return; }
    const dur = Math.round(Number(durationSec));
    if (!Number.isFinite(dur) || dur < 30 || dur > 600) { setError('单集时长需在 30–600 秒之间。'); return; }

    const body: Record<string, unknown> = {
      title: title.trim(),
      logline: logline.trim(),
      audience,
      genre_major: genre,
      genre_minor: subgenre,
      theme,
      style: finalStyle,
      episodes_target: epT,
      duration_target_sec: dur,
      aspect_ratio: aspectRatio,
      source_type: source === 'paste' ? 'manual' : source,
    };
    if (narratorVoiceId) body.narrator_voice_id = narratorVoiceId;
    if (source === 'inspiration') body.source_inspiration_id = Number(inspId);
    if (source === 'paste' && scriptText.trim()) body.script_source_text = scriptText.trim();

    setBusy(true);
    try {
      const project = await api.dramaCreate(body);
      const idem = !!project.idempotent;
      // 时长超过模型稳定产出：不拦，但如实提醒后续可能连续失败（幂等命中不提醒，项目并非本次新建）
      const realDur = Number(project?.duration_target_sec ?? dur);
      if (!idem && Number.isFinite(realDur) && realDur > 120) {
        const r = durationRisk(realDur);
        if (r.afterCreate) {
          const msg = r.afterCreate(Math.round(realDur));
          push('info', '已按你的设置创建', msg);
          // toast 随列表页卸载而消失（创建后立即跳工作台），所以再暂存一份，
          // 由工作台顶部横幅展示一次，确保提醒真的被看到
          stashCreationResult(project.id, { aspect: null, duration: null, notes: [msg], line: null });
        }
      }
      onCreated(project, idem);
    } catch (e) {
      const info = dramaErrInfo(e);
      // 幂等命中：后端返回 200 + 已有项目，不走这里；其余按 422/409 语义提示
      if (info.status === 409) {
        setError(info.detail || '该项目已存在，请稍后在作品库中打开。');
      } else {
        setError(info.detail);
      }
    } finally { setBusy(false); }
  };

  if (!open) return null;
  if (typeof document === 'undefined') return null;

  const srcChip = (active: boolean) => ({
    borderRadius: 'var(--radius-sm)',
    background: active ? 'rgba(var(--brand-600),0.9)' : 'rgb(var(--ink-200))',
    color: active ? 'rgb(var(--color-white))' : 'rgb(var(--ink-700))',
    border: `1px solid ${active ? 'rgba(var(--brand-400),0.7)' : 'rgb(var(--ink-300))'}`,
  });
  const label = 'block text-[12px] font-medium text-white mb-1.5';

  return createPortal(
    <div className="fixed inset-0 z-[70] grid place-items-center p-4" style={{ background: 'rgba(0,0,0,0.72)' }}
      onMouseDown={() => { if (!busy && !aiBusy) onClose(); }}>
      <div className="bg-ink-100 border border-ink-300 w-full max-w-[820px] max-h-[93vh] overflow-hidden flex flex-col animate-scale-in shadow-[0_30px_80px_-20px_rgba(0,0,0,0.9)]"
        style={{ borderRadius: 'var(--radius-md)' }}
        onMouseDown={e => e.stopPropagation()} role="dialog" aria-modal="true" aria-label="新建漫剧">
        {/* 标题栏 */}
        <div className="relative shrink-0 px-5 py-3.5 flex items-center justify-between"
          style={{ borderBottom: '1px solid rgb(var(--ink-300))', background: 'rgb(var(--ink-50))' }}>
          <h3 className="text-[15px] font-semibold text-white">新建漫剧</h3>
          <button type="button" onClick={onClose} disabled={busy || aiBusy} aria-label="关闭"
            className="w-7 h-7 grid place-items-center transition-all text-ink-600 hover:text-ink-900 hover:bg-ink-200"
            style={{ borderRadius: 'var(--radius-xs)' }}>
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><line x1="18" y1="6" x2="6" y2="18" /><line x1="6" y1="6" x2="18" y2="18" /></svg>
          </button>
        </div>

        {/* 内容 */}
        <div className="flex-1 min-h-0 overflow-y-auto px-5 py-4 space-y-4">
          {/* 来源 */}
          <section>
            <div className="text-[12px] font-medium text-white mb-1.5">来源</div>
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
              {([
                { key: 'manual' as const, title: '手动新建', desc: '直接填写项目信息' },
                { key: 'inspiration' as const, title: '灵感导入', desc: '从灵感库带入选题' },
                { key: 'paste' as const, title: '粘贴原著', desc: '附原文供剧本改编' },
              ]).map(it => {
                const active = source === it.key;
                return (
                  <button key={it.key} type="button" className="text-left px-3 py-2 transition-all"
                    style={srcChip(active)} disabled={busy}
                    onClick={() => setSource(it.key)}>
                    <div className="text-[12.5px] font-semibold">{it.title}</div>
                    <div className={`text-[10.5px] mt-0.5 ${active ? 'text-white/70' : 'text-ink-500'}`}>{it.desc}</div>
                  </button>
                );
              })}
            </div>

            {source === 'inspiration' && (
              <div className="mt-2 rounded-lg px-3 py-2.5 space-y-2"
                style={{ background: 'rgb(var(--ink-50))', border: '1px solid rgb(var(--ink-300))' }}>
                <div className="flex items-center gap-2 flex-wrap">
                  <select className="input !py-1.5 text-[12px] flex-1 min-w-[220px]"
                    value={inspId} onChange={e => applyInspiration(e.target.value)} disabled={busy || inspLoading}>
                    <option value="">{inspLoading ? '加载灵感…' : '选择最近灵感'}</option>
                    {inspList.map(it => (
                      <option key={it.id} value={String(it.id)}>
                        #{it.id} · {it.item_date} · {it.title}
                      </option>
                    ))}
                  </select>
                  <input className="input !py-1.5 text-[12px] w-28" placeholder="或直接填 ID" value={inspId}
                    onChange={e => setInspId(e.target.value.replace(/[^\d]/g, ''))}
                    onBlur={() => { if (inspId) applyInspiration(inspId); }} disabled={busy} />
                </div>
                {inspError && <div className="text-[11px]" style={{ color: 'rgb(var(--status-error-fg))' }}>{inspError}</div>}
                <div className="text-[10.5px] text-ink-500">
                  同一灵感重复创建会直接打开已有项目（服务端幂等）。
                </div>
              </div>
            )}

            {source === 'paste' && (
              <div className="mt-2">
                <div className="flex items-center justify-between gap-2 mb-1">
                  <label className="text-[12px] font-medium text-white">原著文本 <span className="text-ink-500 font-normal">可选，≤{SCRIPT_TEXT_MAX.toLocaleString()} 字</span></label>
                  <span className="text-[10.5px] text-ink-500 tabular-nums">{scriptText.length.toLocaleString()} / {SCRIPT_TEXT_MAX.toLocaleString()}</span>
                </div>
                <textarea className="textarea w-full !min-h-[96px] text-[12px] leading-6" maxLength={SCRIPT_TEXT_MAX}
                  value={scriptText} onChange={e => setScriptText(e.target.value)} disabled={busy}
                  placeholder="粘贴原著片段，剧本阶段会作为改编原文输入；不填则纯凭主题原创。" />
              </div>
            )}
          </section>

          {/* 标题 / 卖点 */}
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div>
              <label className={label}>标题 <span className="text-ink-500 font-normal">必填</span></label>
              <input className="input" value={title} maxLength={256} onChange={e => setTitle(e.target.value)} disabled={busy}
                placeholder="如：被宗门除名后我靠养猪成圣" />
            </div>
            <div>
              <label className={label}>一句话卖点 <span className="text-ink-500 font-normal">≤512 字</span></label>
              <input className="input" value={logline} maxLength={512} onChange={e => setLogline(e.target.value)} disabled={busy}
                placeholder="一句话说清钩子" />
            </div>
          </div>

          {/* 受众 / 题材 */}
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
            <div>
              <div className={label}>受众</div>
              <div className="flex gap-2">
                {(['male', 'female'] as const).map(a => (
                  <button key={a} type="button" className="px-3 py-1.5 text-[12px] transition-all" style={srcChip(audience === a)}
                    onClick={() => pickAudience(a)} disabled={busy}>{a === 'male' ? '男频' : '女频'}</button>
                ))}
              </div>
            </div>
            <div>
              <label className={label}>题材大类</label>
              <select className="input" value={genre} onChange={e => pickGenre(e.target.value)} disabled={busy}>
                {options.map(g => <option key={g.name} value={g.name}>{g.name}</option>)}
              </select>
            </div>
            <div>
              <label className={label}>细分题材</label>
              <select className="input" value={subgenre} onChange={e => setSubgenre(e.target.value)} disabled={busy}>
                {subs.map(s => <option key={s} value={s}>{s}</option>)}
              </select>
            </div>
          </div>

          {/* 主题 */}
          <div>
            <div className="flex items-center justify-between gap-2 mb-1.5">
              <label className="text-[12px] font-medium text-white">主题 <span className="text-ink-500 font-normal">必填，核心情绪价值</span></label>
              <div className="flex items-center gap-2">
                <span className="text-[10.5px] text-ink-500 tabular-nums">{theme.length} / 8000</span>
                <button type="button" className="btn-ghost !py-0.5 !px-2 text-[11px]"
                  onClick={optimizeTheme} disabled={aiBusy || busy}>
                  {aiBusy ? '优化中…' : '✨ AI 优化主题'}
                </button>
              </div>
            </div>
            <textarea className="textarea w-full !min-h-[110px] text-[12.5px] leading-6" value={theme} maxLength={8000}
              onChange={e => setTheme(e.target.value)} disabled={busy}
              placeholder="例：底层逆袭 + 反套路金手指，用最卑微的身份打最响的脸。" />
          </div>

          {/* 规格 */}
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
            <div>
              <label className={label}>视觉风格</label>
              <select className="input" value={style} onChange={e => setStyle(e.target.value)} disabled={busy}>
                {STYLES.map(s => <option key={s} value={s}>{s}</option>)}
                <option value={STYLE_CUSTOM}>{STYLE_CUSTOM}</option>
              </select>
            </div>
            <div>
              <label className={label}>目标集数</label>
              <input type="number" className="input" min={1} max={100} value={episodesTarget}
                onChange={e => setEpisodesTarget(Number(e.target.value) || 1)} disabled={busy} />
            </div>
            <div>
              <label className={label}>单集时长（秒）</label>
              <input type="number" className="input" min={30} max={600} step={5} value={durationSec}
                onChange={e => setDurationSec(Number(e.target.value) || 90)} disabled={busy} />
              {/* 常驻说明；超过 120 秒变警告色并追加缺口提示（不阻断提交） */}
              <div className="mt-1 text-[10.5px] leading-4"
                style={{ color: durRisk.over ? 'rgb(var(--status-warn-fg))' : 'rgb(var(--ink-500))' }}>
                {durRisk.base}
                {durRisk.over && <span className="block mt-0.5 font-medium">{durRisk.warn}</span>}
              </div>
            </div>
            <div>
              <label className={label}>画幅</label>
              <select className="input" value={aspectRatio} onChange={e => setAspectRatio(e.target.value as '9:16' | '16:9')} disabled={busy}>
                <option value="9:16">9:16 竖屏</option>
                <option value="16:9">16:9 横屏</option>
              </select>
            </div>
          </div>
          {/* 旁白音色：speaker=0 的台词用；接口不可用时降级提示，不阻塞提交 */}
          <div>
            <label className={label}>
              旁白音色 <span className="text-ink-500 font-normal">旁白台词使用；留空则由系统自动分配</span>
            </label>
            {voicesUnavailable ? (
              <div className="rounded-lg px-3 py-2 text-[11.5px] leading-5"
                style={{ background: 'rgb(var(--ink-50))', border: '1px solid rgb(var(--ink-300))', color: 'rgb(var(--ink-500))' }}>
                音色列表暂不可用，将使用默认音色（配音时自动分配）。
              </div>
            ) : (
              <select className="input" value={narratorVoiceId} disabled={busy || voicesLoading}
                onChange={e => setNarratorVoiceId(e.target.value)}>
                {voicesLoading && <option value="">加载音色…</option>}
                {!voicesLoading && <option value="">（使用默认音色）</option>}
                {voices.map(v => (
                  <option key={v.id} value={v.id}>
                    {v.name}{v.gender ? ` · ${v.gender === 'female' ? '女' : v.gender === 'male' ? '男' : v.gender}` : ''}
                  </option>
                ))}
              </select>
            )}
          </div>

          {style === STYLE_CUSTOM && (
            <div>
              <label className={label}>自定义风格描述</label>
              <input className="input" value={customStyle} maxLength={128} onChange={e => setCustomStyle(e.target.value)}
                placeholder="如：水墨国风 + 高对比冷色调" disabled={busy} />
            </div>
          )}

          {error && (
            <div className="rounded-lg px-3 py-2 text-[12px]"
              style={{ background: 'rgba(var(--status-error-bg),0.1)', border: '1px solid rgba(var(--status-error-bg),0.3)', color: 'rgb(var(--status-error-fg))' }}>
              {error}
            </div>
          )}
        </div>

        {/* 底部操作栏 */}
        <div className="shrink-0 px-5 py-3 flex items-center justify-between gap-3"
          style={{ borderTop: '1px solid rgb(var(--ink-300))', background: 'rgb(var(--ink-50))' }}>
          <span className="text-[10.5px] text-ink-500">集数 1–100 · 单集 30–600 秒 · 创建后可继续编辑</span>
          <div className="flex items-center gap-2">
            <button type="button" className="btn-ghost" disabled={busy || aiBusy} onClick={onClose}>取消</button>
            <button type="button" className="btn-primary" disabled={busy || aiBusy} onClick={submit}>
              {busy ? '创建中…' : '创建并进入工作台'}
            </button>
          </div>
        </div>
      </div>
    </div>,
    document.body
  );
}
