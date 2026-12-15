'use client';

import DramaInlineContent from '@/components/DramaInlineContent';
import { useState, type ReactNode } from 'react';
import type { DramaAsset } from '@/lib/api';
import {
  assetKindLabel, isFieldLocked, roleTypeLabel, sourceLabel, toneChipStyle,
} from '@/lib/drama';

/* ============================================================
   大纲设定（项目级）：五层结构的前四层
   ① 故事大纲 ② 人物小传 ③ 场景设计 ④ 道具设计
   字段来源：`_sources`（user=用户指定 / agent=Agent 判断）
   编辑锁定：`_locked_by_user`（后端重跑 outline 不覆盖）
   规范：docs/ai-manga-ps.md §5.3.0 / §8.1，design-language §3.2/§3.3/§3.4
   ============================================================ */

type FieldDef = { key: string; label: string; long?: boolean; list?: boolean };

const OUTLINE_FIELDS: FieldDef[] = [
  { key: 'synopsis', label: '故事简介', long: true },
  { key: 'selling_points', label: '核心看点', list: true },
  { key: 'protagonist', label: '主角' },
  { key: 'antagonist_force', label: '主要阻力' },
  { key: 'genre_taste', label: '题材与口味' },
  { key: 'total_episodes', label: '总集数' },
  { key: 'episode_duration_sec', label: '单集时长' },
  { key: 'creation_mode', label: '创作模式' },
  { key: 'source_note', label: '来源说明' },
];

/** 人物 12 字段（§8.1.2；name / gender / role_type 已在卡片头展示） */
const CHARACTER_FIELDS: FieldDef[] = [
  { key: 'profile', label: '人物设定', long: true },
  { key: 'drama_function', label: '在本剧的作用' },
  { key: 'tags', label: '标签', list: true },
  { key: 'speech_style', label: '语言风格' },
  { key: 'speech_flaw', label: '说话的破绽' },
  { key: 'memory_hook', label: '设定记忆点', long: true },
  { key: 'arc', label: '弧光' },
  { key: 'under_pressure', label: '被逼急时怎么做' },
  { key: 'addressing_rules', label: '称呼规则' },
  { key: 'first_episode', label: '首次出场' },
  { key: 'key_episodes', label: '关键集次', list: true },
];

/** 场景 5 字段（§8.1.3） */
const SCENE_FIELDS: FieldDef[] = [
  { key: 'drama_function', label: '戏剧作用' },
  { key: 'action_constraints', label: '空间对行动的限制', long: true },
  { key: 'reusable_positions', label: '可复用动作位置', long: true },
  { key: 'locked_prompt', label: '外观锚描述', long: true },
  { key: 'first_episode', label: '首次出场' },
  { key: 'key_episodes', label: '关键集次', list: true },
];

/** 道具 5 字段（§8.1.4） */
const PROP_FIELDS: FieldDef[] = [
  { key: 'drama_function', label: '戏剧作用' },
  { key: 'usage_boundary', label: '使用边界', long: true },
  { key: 'locked_prompt', label: '外观锚描述', long: true },
  { key: 'first_episode', label: '首次出场' },
  { key: 'key_episodes', label: '关键集次', list: true },
];

export function fieldsForKind(kind: string): FieldDef[] {
  if (kind === 'character') return CHARACTER_FIELDS;
  if (kind === 'scene') return SCENE_FIELDS;
  return PROP_FIELDS;
}

/** 字段值格式化：数组顿号、集数/时长/模式本地化 */
export function fmtFieldValue(key: string, v: any): string {
  if (v == null || v === '') return '—';
  if (Array.isArray(v)) return v.length ? v.join('、') : '—';
  if (key === 'total_episodes') return `${v} 集`;
  if (key === 'episode_duration_sec') return `${v} 秒`;
  if (key === 'creation_mode') return v === 'adaptation' ? '改编' : v === 'original' ? '原创' : String(v);
  if (key === 'first_episode') return `第 ${v} 集`;
  if (key === 'key_episodes') return `${v}`;
  return String(v);
}

function SourceTag({ source }: { source?: string | null }) {
  const m = sourceLabel(source);
  const st = toneChipStyle(m.tone);
  return (
    <span className="chip !py-0.5 !px-1.5 text-[9.5px]" style={{ background: st.background, color: st.color }}>
      {m.label}
    </span>
  );
}

/** 分组容器（角色 / 场景 / 道具） */
export function AssetGroup({ title, count, note, children }: {
  title: string; count: number; note?: string; children: ReactNode;
}) {
  return (
    <div className="space-y-2.5">
      <div className="flex items-center gap-2 flex-wrap">
        <div className="text-[12px] font-semibold text-white">{title}</div>
        <span className="chip-soft chip !py-0.5">{count}</span>
        {note && <span className="text-[10.5px] text-ink-500">{note}</span>}
      </div>
      <div className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-3 gap-3">{children}</div>
    </div>
  );
}

/** 单条资产的可编辑设定卡（人物 / 场景 / 道具共用） */
function AssetProfileCard({ asset, fields, onSave }: {
  asset: DramaAsset;
  fields: FieldDef[];
  onSave: (assetId: number, patch: Record<string, unknown>) => Promise<boolean>;
}) {
  const profile = asset.profile_json || {};
  const sources: Record<string, string> = (profile._sources as Record<string, string>) || {};
  const lockedList: string[] = Array.isArray(profile._locked_by_user) ? profile._locked_by_user.map(String) : [];
  const [open, setOpen] = useState(false);
  const [editKey, setEditKey] = useState<string | null>(null);
  const [editVal, setEditVal] = useState('');
  const [busy, setBusy] = useState(false);

  const startEdit = (f: FieldDef) => {
    setEditKey(f.key);
    const v = profile[f.key];
    setEditVal(Array.isArray(v) ? v.join('、') : String(v ?? ''));
  };

  const commit = async (f: FieldDef) => {
    const raw = editVal.trim();
    let val: unknown = raw;
    if (f.list) val = raw ? raw.split(/[、,，]/).map(x => x.trim()).filter(Boolean) : [];
    if (f.key === 'first_episode') {
      const n = Math.round(Number(raw));
      val = Number.isFinite(n) && n > 0 ? n : null;
    }
    if (f.key === 'key_episodes') {
      val = raw
        ? raw.split(/[、,，\s]+/).map(x => Math.round(Number(x))).filter(n => Number.isFinite(n) && n > 0)
        : [];
    }
    setBusy(true);
    const ok = await onSave(asset.id, { [f.key]: val });
    setBusy(false);
    if (ok) setEditKey(null);
  };

  return (
    <div className="glass-panel p-3.5 space-y-2">
      <div className="flex items-center gap-2 min-w-0 flex-wrap">
        <span className="text-[13px] font-medium text-white truncate">{asset.name}</span>
        <span className="chip-soft chip !py-0.5">{assetKindLabel(asset.kind)}</span>
        {asset.role_type && <span className="chip-soft chip !py-0.5">{roleTypeLabel(asset.kind, asset.role_type)}</span>}
        {lockedList.length > 0 && (
          <span className="chip !py-0.5" style={toneChipStyle('warn')}
            title={`已锁定字段：${lockedList.join('、')}`}>
            <span className="badge-dot" style={{ background: 'rgb(var(--status-warn-fg))' }} />
            已锁定 {lockedList.length}
          </span>
        )}
      </div>

      {!open && (
        <div className="text-[11.5px] text-ink-600 leading-6">
          {String(profile.profile || profile.drama_function || asset.drama_function || '—')}
        </div>
      )}

      {open && (
        <div className="space-y-2">
          {fields.map(f => {
            const locked = isFieldLocked(profile, f.key);
            const editing = editKey === f.key;
            return (
              <div key={f.key} className="text-[11.5px] leading-6">
                <div className="flex items-center gap-1.5 flex-wrap">
                  <span className="text-ink-500 shrink-0">{f.label}</span>
                  <SourceTag source={sources[f.key]} />
                  {locked && (
                    <span className="chip !py-0.5 !px-1.5 text-[9.5px]" style={toneChipStyle('warn')}
                      title="已由你编辑，重新生成大纲时不会被覆盖">已锁定</span>
                  )}
                  {!editing && (
                    <button type="button" className="btn-ghost !py-1 !px-2 text-[11px] ml-auto shrink-0"
                      onClick={() => startEdit(f)}>编辑</button>
                  )}
                </div>
                {editing ? (
                  <div className="mt-1 space-y-1">
                    {f.long ? (
                      <textarea className="textarea w-full !min-h-[64px] text-[11.5px] leading-5" value={editVal}
                        onChange={e => setEditVal(e.target.value)} />
                    ) : (
                      <input className="input !py-1 text-[11.5px]" value={editVal}
                        onChange={e => setEditVal(e.target.value)} />
                    )}
                    <div className="flex items-center gap-1.5 flex-wrap">
                      <button type="button" className="btn-primary !py-0.5 !px-2 text-[10.5px]" disabled={busy}
                        onClick={() => commit(f)}>{busy ? '保存中…' : '保存'}</button>
                      <button type="button" className="btn-ghost !py-0.5 !px-2 text-[10.5px]" disabled={busy}
                        onClick={() => setEditKey(null)}>取消</button>
                      {f.list && <span className="text-[10px] text-ink-500">多个用「、」分隔</span>}
                    </div>
                  </div>
                ) : (
                  <div className={`text-ink-700 ${f.long ? 'whitespace-pre-wrap' : ''}`}>
                    {fmtFieldValue(f.key, profile[f.key])}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      <button type="button" className="btn-ghost w-full !py-1 text-[11px]" onClick={() => setOpen(v => !v)}>
        {open ? '收起设定' : '展开全部字段'}
      </button>
    </div>
  );
}

/** 大纲设定主面板 */
export default function OutlineTab({ outline, assets, running, enabled, busy, onGenerate, onSaveAsset, dramaId, push, onContentSaved, view = 'all' }: {
  outline: Record<string, any> | null;
  assets: DramaAsset[];
  running: boolean;
  enabled: { ok: boolean; why?: string };
  busy: boolean;
  /** force=false 首次生成；true 重新生成（由父级弹确认框） */
  onGenerate: (force: boolean) => void;
  onSaveAsset: (assetId: number, patch: Record<string, unknown>) => Promise<boolean>;
  /** 渲染范围：all=全部；outline=仅①故事大纲；assets=仅②③④设定（总纲/设定两个 Tab 拆分用） */
  view?: 'all' | 'outline' | 'assets';
  /** 全局大纲原位编辑用（内容编辑接口）；缺省则不渲染原位块 */
  dramaId?: string;
  push?: (kind: 'success' | 'error' | 'info', title: string, detail?: string) => void;
  onContentSaved?: (resp: any) => void;
}) {
  const showOutline = view === 'all' || view === 'outline';
  const showAssets = view === 'all' || view === 'assets';
  const has = !!outline && Object.keys(outline).length > 0;
  const sources: Record<string, string> = ((outline?._sources as Record<string, string>) || {});
  const characters = assets.filter(a => a.kind === 'character');
  const scenes = assets.filter(a => a.kind === 'scene');
  const props = assets.filter(a => a.kind === 'prop');

  /* ---- 未生成：说明 + 主按钮 / 生成中进度 ---- */
  if (!has && !showOutline) {
    return (
      <div className="glass-panel py-12 text-center">
        <div className="text-[13px] text-ink-500">还没有设定</div>
        <div className="text-[11.5px] text-ink-500 mt-1">请先到「总纲」生成大纲与设定</div>
      </div>
    );
  }
  if (!has) {
    return (
      <div className="glass-panel p-4 sm:p-5 space-y-3">
        <div className="text-[12.5px] font-semibold text-white">大纲与设定（项目级，一次生成）</div>
        <div className="text-[11.5px] text-ink-600 leading-6">
          一次调用产出五层结构的前四层：① 故事大纲、② 人物小传、③ 场景设计、④ 道具设计。
          人物 / 场景 / 道具的 id 自此固定，之后每集剧本只生成 ⑤ 分集（分场正文 + 逐镜分镜）。
        </div>
        {running ? (
          <div className="space-y-2">
            <div className="flex items-center gap-2 text-[12px] text-ink-700">
              <span className="w-3.5 h-3.5 border-2 border-brand-400 border-t-transparent rounded-full animate-spin" />
              正在生成大纲与设定
            </div>
            <div className="progress-track"><div className="progress-fill animate-pulse-soft" style={{ width: '38%' }} /></div>
            <div className="text-[10.5px] text-ink-500">四层内容较长，通常需要 1–3 分钟；完成后自动刷新。</div>
          </div>
        ) : (
          <>
            <button className="btn-primary" disabled={!enabled.ok || busy} title={enabled.why}
              onClick={() => onGenerate(false)}>
              {busy ? '提交中…' : '生成大纲与设定'}
            </button>
            {!enabled.ok && enabled.why && <div className="text-[10.5px] text-ink-500">{enabled.why}</div>}
          </>
        )}
      </div>
    );
  }

  /* ---- 已生成：四块展示 ---- */
  return (
    <div className="space-y-4">
      <div className="glass-panel p-4 sm:p-5">
        <div className="flex items-start justify-between gap-3 flex-wrap">
          <div className="min-w-0">
            <div className="text-[12.5px] font-semibold text-white">大纲与设定</div>
            <div className="text-[11px] text-ink-500 mt-0.5">
              角色 {characters.length} · 场景 {scenes.length} · 道具 {props.length}
              {' · '}被你编辑过的字段已锁定，重新生成不覆盖
            </div>
          </div>
          {showOutline && (
            <button className="btn-ghost shrink-0" disabled={!enabled.ok || busy || running} title={enabled.why}
              onClick={() => onGenerate(true)}>
              {busy ? '提交中…' : running ? '生成中…' : '重新生成'}
            </button>
          )}
        </div>
      </div>

      {/* ① 故事大纲 */}
      {showOutline && (
      <div className="glass-panel p-4 sm:p-5">
        <div className="text-[12.5px] font-semibold text-white mb-2">① 故事大纲</div>
        {dramaId && push && (
          <div className="mb-3 pb-3" style={{ borderBottom: '1px solid rgb(var(--ink-300))' }}>
            <DramaInlineContent
              targetType="project_outline" targetId={dramaId} label="全局大纲"
              push={push} onSaved={onContentSaved} />
          </div>
        )}
        <div className="space-y-2">
          {OUTLINE_FIELDS.map(f => {
            const v = outline[f.key];
            if (v == null || v === '') return null;
            return (
              <div key={f.key} className="text-[12px] leading-6">
                <div className="flex items-center gap-1.5 flex-wrap">
                  <span className="text-ink-500 text-[11px]">{f.label}</span>
                  <SourceTag source={sources[f.key]} />
                </div>
                <div className={`text-ink-700 ${f.long ? 'whitespace-pre-wrap' : ''}`}>{fmtFieldValue(f.key, v)}</div>
              </div>
            );
          })}
        </div>
      </div>
      )}

      {/* ② 人物小传 */}
      {showAssets && (<>
      <div className="glass-panel p-4 sm:p-5 space-y-2.5">
        <div className="flex items-center gap-2">
          <div className="text-[12.5px] font-semibold text-white">② 人物小传</div>
          <span className="chip-soft chip !py-0.5">{characters.length}</span>
        </div>
        {characters.length === 0 ? (
          <div className="text-[11.5px] text-ink-500 py-3">暂无人物设定</div>
        ) : (
          <div className="grid grid-cols-1 xl:grid-cols-2 gap-3">
            {characters.map(a => (
              <AssetProfileCard key={a.id} asset={a} fields={CHARACTER_FIELDS} onSave={onSaveAsset} />
            ))}
          </div>
        )}
      </div>

      {/* ③ 场景设计 */}
      <div className="glass-panel p-4 sm:p-5 space-y-2.5">
        <div className="flex items-center gap-2">
          <div className="text-[12.5px] font-semibold text-white">③ 场景设计</div>
          <span className="chip-soft chip !py-0.5">{scenes.length}</span>
        </div>
        {scenes.length === 0 ? (
          <div className="text-[11.5px] text-ink-500 py-3">暂无场景设定</div>
        ) : (
          <div className="grid grid-cols-1 xl:grid-cols-2 gap-3">
            {scenes.map(a => (
              <AssetProfileCard key={a.id} asset={a} fields={SCENE_FIELDS} onSave={onSaveAsset} />
            ))}
          </div>
        )}
      </div>

      {/* ④ 道具设计 */}
      <div className="glass-panel p-4 sm:p-5 space-y-2.5">
        <div className="flex items-center gap-2 flex-wrap">
          <div className="text-[12.5px] font-semibold text-white">④ 道具设计</div>
          <span className="chip-soft chip !py-0.5">{props.length}</span>
          <span className="text-[10.5px] text-ink-500">道具不出定妆图，只以文字锚参与出图</span>
        </div>
        {props.length === 0 ? (
          <div className="text-[11.5px] text-ink-500 py-3">暂无道具设定</div>
        ) : (
          <div className="grid grid-cols-1 xl:grid-cols-2 gap-3">
            {props.map(a => (
              <AssetProfileCard key={a.id} asset={a} fields={PROP_FIELDS} onSave={onSaveAsset} />
            ))}
          </div>
        )}
      </div>
      </>)}
    </div>
  );
}
