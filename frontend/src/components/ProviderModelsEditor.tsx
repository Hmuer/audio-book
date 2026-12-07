'use client';

/**
 * 多厂商模型配置编辑器（Cherry Studio 风格）
 *
 * 每个厂商是一张可折叠卡片：
 *  - 厂商名 + 启用开关
 *  - API Key（一个厂商一份；TTS 与 LLM 共用）
 *  - Base URL（厂商域名）
 *  - 模型列表（可添加 / 删除 / 编辑 label + id + kind）
 *
 * 卡片外独立"激活模型"区域：
 *  - TTS 激活：选择一个 provider + 该 provider 下的某个 tts 模型
 *  - LLM 激活：选择一个 provider + 该 provider 下的某个 llm 模型
 *
 * 设计要点：
 *  - 单 API key 设计：一个厂商只需一个 key（用户已确认 TTS/LLM 共用）
 *  - 模型不区分 pro/fast
 *  - 增删厂商、修改模型即时反映到「激活模型」下拉
 */

import { useEffect, useMemo, useState } from 'react';
import { api, ProviderConfig, ProviderModel, ProvidersConfig, ActiveModel } from '@/lib/api';

type IconName = 'plus' | 'trash' | 'check';

function Icon({ name, size = 14 }: { name: IconName; size?: number }) {
  const c = {
    width: size, height: size, viewBox: '0 0 24 24', fill: 'none',
    stroke: 'currentColor', strokeWidth: 1.9,
    strokeLinecap: 'round' as const, strokeLinejoin: 'round' as const,
  };
  switch (name) {
    case 'plus':
      return (
        <svg {...c}>
          <line x1="12" y1="5" x2="12" y2="19" />
          <line x1="5" y1="12" x2="19" y2="12" />
        </svg>
      );
    case 'trash':
      return (
        <svg {...c}>
          <polyline points="3 6 5 6 21 6" />
          <path d="M19 6l-1 14a2 2 0 01-2 2H8a2 2 0 01-2-2L5 6" />
          <path d="M10 11v6M14 11v6" />
          <path d="M9 6V4a1 1 0 011-1h4a1 1 0 011 1v2" />
        </svg>
      );
    case 'check':
      return (
        <svg {...c}>
          <polyline points="20 6 9 17 4 12" />
        </svg>
      );
  }
}

/**
 * 显眼的开关：左侧状态徽标 + 大号拨片
 * - 启用：品牌色背景 + 右侧"已启用"文字 + 拨片右移
 * - 停用：灰底 + 右侧"已停用"文字 + 拨片左移
 * 用 button 而不是 checkbox，键盘 / 屏幕阅读器友好；
 * 视觉上比"两个小圆点"明显得多。
 */
function ToggleSwitch({
  enabled, onChange, disabled,
}: {
  enabled: boolean;
  onChange: (next: boolean) => void;
  disabled?: boolean;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={enabled}
      onClick={() => !disabled && onChange(!enabled)}
      disabled={disabled}
      title={enabled ? '点击停用此厂商' : '点击启用此厂商'}
      className={`group inline-flex items-center gap-2 rounded-full border pl-1 pr-3 h-7 transition-all shrink-0 select-none
        ${enabled
            ? 'bg-brand-500/20 border-brand-500/50 hover:bg-brand-500/30'
            : 'bg-white/[0.04] border-white/[0.08] hover:border-white/[0.2] hover:bg-white/[0.07]'}
        ${disabled ? 'opacity-50 cursor-not-allowed' : 'cursor-pointer'}
      `}
    >
      {/* 拨片 */}
      <span
        className={`relative inline-block w-9 h-4 rounded-full transition-colors ${
          enabled ? 'bg-brand-500' : 'bg-white/[0.15]'
        }`}
      >
        <span
          className={`absolute top-0.5 left-0.5 w-3 h-3 rounded-full bg-white shadow transition-transform ${
            // 凹槽 w-9(36) - 拨片 w-3(12) - left-0.5(2) = 22，
            // 启用时再 translate-x-[22px] → 拨片右边沿贴齐凹槽右边沿，不再溢出。
            enabled ? 'translate-x-[22px]' : 'translate-x-0'
          }`}
        />
      </span>
      {/* 文字徽标 */}
      <span
        className={`text-[11px] font-semibold tracking-wide ${
          enabled ? 'text-brand-200' : 'text-ink-500'
        }`}
      >
        {enabled ? '已启用' : '已停用'}
      </span>
    </button>
  );
}

function MicIcon({ size = 12 }: { size?: number }) {
  const c = {
    width: size, height: size, viewBox: '0 0 24 24', fill: 'none',
    stroke: 'currentColor', strokeWidth: 1.9,
    strokeLinecap: 'round' as const, strokeLinejoin: 'round' as const,
  };
  return (
    <svg {...c}>
      <path d="M12 1a3 3 0 00-3 3v8a3 3 0 006 0V4a3 3 0 00-3-3z" />
      <path d="M19 10v2a7 7 0 01-14 0v-2" />
      <line x1="12" y1="19" x2="12" y2="23" />
      <line x1="8" y1="23" x2="16" y2="23" />
    </svg>
  );
}

function BrainIcon({ size = 12 }: { size?: number }) {
  const c = {
    width: size, height: size, viewBox: '0 0 24 24', fill: 'none',
    stroke: 'currentColor', strokeWidth: 1.9,
    strokeLinecap: 'round' as const, strokeLinejoin: 'round' as const,
  };
  return (
    <svg {...c}>
      <path d="M9.5 2A2.5 2.5 0 0112 4.5v15a2.5 2.5 0 01-4.96.44 2.5 2.5 0 01-2.96-3.08 3 3 0 01-.34-5.58 2.5 2.5 0 01.66-4.92 2.5 2.5 0 014.6-2.36z" />
      <path d="M14.5 2A2.5 2.5 0 0012 4.5v15a2.5 2.5 0 004.96.44 2.5 2.5 0 002.96-3.08 3 3 0 00.34-5.58 2.5 2.5 0 00-.66-4.92 2.5 2.5 0 00-4.6-2.36z" />
    </svg>
  );
}

function FilmIcon({ size = 12 }: { size?: number }) {
  const c = {
    width: size, height: size, viewBox: '0 0 24 24', fill: 'none',
    stroke: 'currentColor', strokeWidth: 1.9,
    strokeLinecap: 'round' as const, strokeLinejoin: 'round' as const,
  };
  return (
    <svg {...c}>
      <rect x="3" y="4" width="18" height="16" rx="2" />
      <path d="M7 4v16M17 4v16M3 9h4M3 15h4M17 9h4M17 15h4" />
    </svg>
  );
}

function genId(prefix: string) {
  return `${prefix}_${Math.random().toString(36).slice(2, 8)}`;
}

function makeEmptyProvider(label?: string): ProviderConfig {
  return {
    id: genId('p'),
    label: label ?? '新厂商',
    enabled: false,
    api_key: '',
    base_url: '',
    models: [],
  };
}

type ModelKind = 'tts' | 'llm' | 'image' | 'video';
function getModelsOfKind(p: ProviderConfig, kind: ModelKind): ProviderModel[] {
  return p.models.filter(m => m.kind === kind);
}

// =====================================================================
// 主组件
// =====================================================================
export default function ProviderModelsEditor() {
  const [cfg, setCfg] = useState<ProvidersConfig | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const [showKey, setShowKey] = useState<Record<string, boolean>>({});
  // [本地编辑草稿，与远端分离；保存时整体替换
  const [draft, setDraft] = useState<ProvidersConfig | null>(null);
  // 豆包官方 TTS 模型选项
  const [doubaoOptions, setDoubaoOptions] = useState<{
    tts_resource_ids: { id: string; label: string; description: string }[];
  } | null>(null);

  const load = async () => {
    try {
      const data = await api.providersGet();
      setCfg(data);
      setDraft(data);
      setErr(null);
    } catch (e: any) {
      setErr(String(e?.message || e));
    }
  };

  // 启动时拉豆包模型选项（失败也不影响主流程）
  useEffect(() => {
    api.doubaoModelOptions()
      .then(setDoubaoOptions)
      .catch(e => {
        // 静默失败：仍允许自由文本输入（select 不会渲染）
        console.warn('豆包模型选项加载失败:', e);
      });
  }, []);

  useEffect(() => { load(); }, []);

  // 比较 draft 与远端（cfg），判定是否脏
  const isDirty = useMemo(() => {
    if (!cfg || !draft) return false;
    return JSON.stringify(cfg.providers) !== JSON.stringify(draft.providers)
      || JSON.stringify(cfg.active) !== JSON.stringify(draft.active);
  }, [cfg, draft]);

  if (!draft) {
    return (
      <div className="rounded-lg border border-ink-300/70 bg-ink-200 text-center py-12">
        <div className="mx-auto w-8 h-8 rounded-full border-2 border-brand-500/30 border-t-brand-500 animate-spin mb-3" />
        <div className="text-sm text-ink-500">加载厂商配置…</div>
        {err && <div className="mt-2 text-xs text-rose-300">{err}</div>}
      </div>
    );
  }

  // ---------- 厂商操作 ----------
  const updateProvider = (idx: number, patch: Partial<ProviderConfig>) => {
    const next = [...draft.providers];
    next[idx] = { ...next[idx], ...patch };
    setDraft({ ...draft, providers: next });
  };

  const addProvider = () => {
    const np = makeEmptyProvider('新厂商');
    setDraft({ ...draft, providers: [...draft.providers, np] });
  };

  const removeProvider = (idx: number) => {
    const removed = draft.providers[idx];
    const next = draft.providers.filter((_, i) => i !== idx);
    // 同步清理 active（如果指向被删厂商）
    const newActive = { ...draft.active };
    if (newActive.tts.provider_id === removed.id) {
      newActive.tts = { provider_id: null, model_id: null };
    }
    if (newActive.llm.provider_id === removed.id) {
      newActive.llm = { provider_id: null, model_id: null };
    }
    if (newActive.image?.provider_id === removed.id) {
      newActive.image = { provider_id: null, model_id: null };
    }
    if (newActive.video?.provider_id === removed.id) {
      newActive.video = { provider_id: null, model_id: null };
    }
    setDraft({ ...draft, providers: next, active: newActive });
  };

  // ---------- 模型操作 ----------
  const updateModel = (pIdx: number, globalMIdx: number, patch: Partial<ProviderModel>) => {
    const next = [...draft.providers];
    const p = { ...next[pIdx] };
    const models = [...p.models];
    models[globalMIdx] = { ...models[globalMIdx], ...patch };
    p.models = models;
    next[pIdx] = p;

    // 改 kind 时清理 active
    const newActive = { ...draft.active };
    if (patch.kind) {
      const newKind = patch.kind;
      const m = models[globalMIdx];
      if (newActive.tts.provider_id === p.id && newActive.tts.model_id === m.id && m.kind !== 'tts') {
        newActive.tts = { provider_id: null, model_id: null };
      }
      if (newActive.llm.provider_id === p.id && newActive.llm.model_id === m.id && m.kind !== 'llm') {
        newActive.llm = { provider_id: null, model_id: null };
      }
      if (newActive.image?.provider_id === p.id && newActive.image.model_id === m.id && m.kind !== 'image') {
        newActive.image = { provider_id: null, model_id: null };
      }
      if (newActive.video?.provider_id === p.id && newActive.video.model_id === m.id && m.kind !== 'video') {
        newActive.video = { provider_id: null, model_id: null };
      }
    }
    setDraft({ ...draft, providers: next, active: newActive });
  };

  const addModel = (pIdx: number, kind: ModelKind) => {
    const next = [...draft.providers];
    const p = { ...next[pIdx] };
    const newModel: ProviderModel = {
      id: '',
      label: kind === 'tts' ? '新语音模型' : kind === 'llm' ? '新语言模型' : kind === 'video' ? '新视频模型' : '新图片模型',
      kind,
      ...(kind === 'llm' ? { thinking: false } : {}),
    };
    p.models = [...p.models, newModel];
    next[pIdx] = p;
    setDraft({ ...draft, providers: next });
  };

  const removeModel = (pIdx: number, globalMIdx: number) => {
    const next = [...draft.providers];
    const p = { ...next[pIdx] };
    const removed = p.models[globalMIdx];
    p.models = p.models.filter((_, i) => i !== globalMIdx);
    next[pIdx] = p;
    // 同步清理 active
    const newActive = { ...draft.active };
    if (newActive.tts.provider_id === p.id && newActive.tts.model_id === removed.id) {
      newActive.tts = { provider_id: null, model_id: null };
    }
    if (newActive.llm.provider_id === p.id && newActive.llm.model_id === removed.id) {
      newActive.llm = { provider_id: null, model_id: null };
    }
    if (newActive.image?.provider_id === p.id && newActive.image.model_id === removed.id) {
      newActive.image = { provider_id: null, model_id: null };
    }
    if (newActive.video?.provider_id === p.id && newActive.video.model_id === removed.id) {
      newActive.video = { provider_id: null, model_id: null };
    }
    setDraft({ ...draft, providers: next, active: newActive });
  };

  // ---------- active 操作 ----------
  const setActive = (kind: ModelKind, provider_id: string | null, model_id: string | null) => {
    setDraft({
      ...draft,
      active: { ...draft.active, [kind]: { provider_id, model_id } },
    });
  };

  // ---------- 保存 ----------
  const onSave = async () => {
    if (!draft) return;
    setSaving(true);
    setMsg(null);
    try {
      // 校验：激活项必须能找到对应模型且 kind 匹配
      for (const kind of ['tts', 'llm', 'image', 'video'] as const) {
        const a = draft.active[kind];
        if (!a?.provider_id || !a?.model_id) continue;
        const p = draft.providers.find(x => x.id === a.provider_id);
        if (!p) throw new Error(`active.${kind}.provider_id 找不到厂商 ${a.provider_id}`);
        const m = p.models.find(x => x.id === a.model_id);
        if (!m) throw new Error(`active.${kind}.model_id 找不到模型 ${a.model_id}`);
        if (m.kind !== kind) throw new Error(`active.${kind} 指向的模型 kind=${m.kind}，与角色不匹配`);
      }
      const res = await api.providersUpdate(draft);
      setMsg({ ok: true, text: `已保存 ${res.providers.length} 个厂商配置。${res.note ?? ''}` });
      await load();
      window.dispatchEvent(new Event('app:voices-refreshed'));
    } catch (e: any) {
      setMsg({ ok: false, text: String(e?.message || e) });
    } finally {
      setSaving(false);
      setTimeout(() => setMsg(null), 6000);
    }
  };

  const onReset = () => {
    if (cfg) setDraft(cfg);
    setMsg(null);
  };

  // 计算可激活的厂商（已启用 + 含对应 kind 模型）
  const ttsProviders = draft.providers.filter(p => p.enabled && getModelsOfKind(p, 'tts').length > 0);
  const llmProviders = draft.providers.filter(p => p.enabled && getModelsOfKind(p, 'llm').length > 0);
  const imageProviders = draft.providers.filter(p => p.enabled && getModelsOfKind(p, 'image').length > 0);
  const videoProviders = draft.providers.filter(p => p.enabled && getModelsOfKind(p, 'video').length > 0);

  return (
    <div className="space-y-5">
      {/* 头部 */}
      <div className="flex items-end justify-between gap-4 flex-wrap">
        <div>
          <h2 className="text-[22px] font-semibold text-white leading-tight">模型厂商</h2>
          <p className="mt1 text-sm text-ink-500">
            配置多家 AI 厂商的 API Key 与模型 · 选择激活的 TTS / LLM / 图片 / 视频模型
          </p>
        </div>
        <div className="flex items-center gap-2">
          <button className="btn-ghost" onClick={onReset} disabled={saving || !isDirty}>重置</button>
          <button className="btn-primary" onClick={onSave} disabled={saving || !isDirty}>
            {saving ? '保存中…' : `保存${isDirty ? ' *' : ''}`}
          </button>
        </div>
      </div>

      {/* 提示 */}
      {msg && (
        <div className={`rounded-md px-4 py-3 text-sm flex items-center gap-2 whitespace-pre-wrap ${
          msg.ok
            ? 'border border-lime-500/30 bg-lime-500/10 text-lime-200'
            : 'border border-rose-500/30 bg-rose-500/10 text-rose-200'
        }`}>
          <span className="shrink-0"><Icon name={msg.ok ? 'check' : 'plus'} /></span>
          <span>{msg.text}</span>
        </div>
      )}

      {/* 激活模型区 */}
      <div className="rounded-lg border border-ink-300/70 bg-ink-200 overflow-hidden">
        <div className="px-4 py-3 border-b border-ink-300/70 flex items-center gap-3">
          <span className="w-7 h-7 grid place-items-center text-brand-300 bg-brand-500/10 border border-brand-500/20 shrink-0" style={{ borderRadius: 'var(--radius-xs)' }}>
            <Icon name="check" size={14} />
          </span>
          <div>
            <div className="text-sm font-semibold text-white">当前激活</div>
            <div className="text-xs text-ink-500">选择项目实际使用的 TTS / LLM / 图片 / 视频模型（仅启用且含对应类型模型的厂商可选）</div>
          </div>
        </div>
        <div className="p-4 grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
          <ActiveSelector
            kind="tts"
            icon={<MicIcon />}
            label="激活 TTS"
            providers={ttsProviders}
            value={draft.active.tts}
            onChange={(pid, mid) => setActive('tts', pid, mid)}
          />
          <ActiveSelector
            kind="llm"
            icon={<BrainIcon />}
            label="LLM 模型"
            providers={llmProviders}
            value={draft.active.llm}
            onChange={(pid, mid) => setActive('llm', pid, mid)}
          />
          <ActiveSelector
            kind="image"
            icon={<BrainIcon />}
            label="图片模型"
            providers={imageProviders}
            value={draft.active.image || { provider_id: null, model_id: null }}
            onChange={(pid, mid) => setActive('image', pid, mid)}
          />
          <ActiveSelector
            kind="video"
            icon={<FilmIcon />}
            label="激活视频"
            providers={videoProviders}
            value={draft.active.video || { provider_id: null, model_id: null }}
            onChange={(pid, mid) => setActive('video', pid, mid)}
            hint="未激活时 AI 漫剧视频阶段显示「待配置视频模型」，仍可合成图文版"
          />
        </div>
      </div>

      {/* 厂商卡片列表 */}
      <div className="space-y-3">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-3">
            <h3 className="text-sm font-semibold text-white">厂商列表</h3>
            <div className="flex items-center gap-1.5">
              <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-medium bg-brand-500/15 text-brand-200 border border-brand-500/30">
                <span className="w-1.5 h-1.5 rounded-full bg-brand-400" />
                {draft.providers.filter(p => p.enabled).length} 已启用
              </span>
              <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-medium bg-white/[0.04] text-ink-500 border border-white/[0.08]">
                {draft.providers.filter(p => !p.enabled).length} 已停用
              </span>
            </div>
          </div>
          <button onClick={addProvider} className="btn-ghost !py-1 !px-3 text-xs">
            <Icon name="plus" size={13} />
            新增厂商
          </button>
        </div>
        {draft.providers.length === 0 ? (
          <div className="rounded-lg border border-dashed border-ink-300/70 py-10 text-center text-xs text-ink-500">
            暂无厂商，点击「新增厂商」开始添加
          </div>
        ) : (
          draft.providers.map((p, i) => (
            <ProviderCard
              // key 用数组下标而非 p.id：id 输入框正在编辑时，
              // 若 key 跟随 p.id 变化会让整张卡片卸载重建、输入框每敲一字就失焦。
              key={i}
              p={p}
              pIdx={i}
              isSecretShown={field => !!showKey[`${p.id}:${field}`]}
              onToggleSecret={field =>
                setShowKey(s => ({ ...s, [`${p.id}:${field}`]: !s[`${p.id}:${field}`] }))
              }
              onUpdateProvider={updateProvider}
              onRemove={removeProvider}
              onUpdateModel={updateModel}
              onAddModel={addModel}
              onRemoveModel={removeModel}
              doubaoTtsOptions={doubaoOptions?.tts_resource_ids}
            />
          ))
        )}
      </div>

      <div className="text-[11px] text-ink-500 leading-relaxed">
        保存后即时生效（修改 <span className="font-mono">PROVIDERS_CONFIG</span> 与 <span className="font-mono">ACTIVE_*</span> 字段），
        配置自动持久化到 data/providers_config.json，重启后端自动恢复。
      </div>
    </div>
  );
}

// =====================================================================
// 子组件：敏感字段输入
// 后端 GET 对 api_key / secret / app_id
// 一律返回 "***LAST4" 占位（或空串）。本组件统一处理三种状态：
//  - 未改动 → 原样提交占位符，后端保留旧值
//  - 点「重写」→ 清空，等待用户填入新值
//  - 用户输入 → 作为新值提交（覆盖）
// =====================================================================
function SecretInput({
  value, onChange, placeholder, visible, onToggleVisible,
}: {
  value: string;
  onChange: (next: string) => void;
  placeholder: string;
  visible: boolean;
  onToggleVisible: () => void;
}) {
  const isPlaceholder = typeof value === 'string' && value.startsWith('***');
  return (
    <div className="relative">
      <input
        type={visible ? 'text' : 'password'}
        value={value}
        onChange={e => {
          const v = e.target.value;
          // 占位符状态下用户只在掩码内编辑 → 视为未改动，保留占位符再次提交
          onChange(isPlaceholder && v.startsWith('***') ? value : v);
        }}
        placeholder={isPlaceholder ? '点「重写」填入新值' : placeholder}
        spellCheck={false}
        autoComplete="off"
        className="input-base w-full !pr-20 font-mono !text-xs"
      />
      <div className="absolute right-2 top-1/2 -translate-y-1/2 flex items-center gap-1">
        {isPlaceholder && (
          <button
            type="button"
            onClick={() => onChange('')}
            className="text-[11px] text-ink-500 hover:text-brand-300 px-1.5 py-0.5"
            title="清空当前值，填入新的"
          >
            重写
          </button>
        )}
        <button
          type="button"
          onClick={onToggleVisible}
          className="text-[11px] text-ink-500 hover:text-ink-700 px-1.5 py-0.5"
        >
          {visible ? '隐藏' : '显示'}
        </button>
      </div>
    </div>
  );
}

// =====================================================================
// 子组件：单厂商卡片
// =====================================================================
function ProviderCard({
  p, pIdx, isSecretShown, onToggleSecret, onUpdateProvider, onRemove,
  onUpdateModel, onAddModel, onRemoveModel,
  doubaoTtsOptions,
}: {
  p: ProviderConfig;
  pIdx: number;
  /** 某个敏感字段是否明文显示（key 为字段名） */
  isSecretShown: (field: string) => boolean;
  onToggleSecret: (field: string) => void;
  onUpdateProvider: (idx: number, patch: Partial<ProviderConfig>) => void;
  onRemove: (idx: number) => void;
  onUpdateModel: (pIdx: number, globalMIdx: number, patch: Partial<ProviderModel>) => void;
  onAddModel: (pIdx: number, kind: ModelKind) => void;
  onRemoveModel: (pIdx: number, globalMIdx: number) => void;
  /** 豆包 TTS 模型下拉选项（已存在的官方 resource_id）。未提供时回退到自由文本。 */
  doubaoTtsOptions?: { id: string; label: string; description: string }[];
}) {
  // 豆包厂商：id 含 doubao。用于展示 5 个专属凭据与 2 个专属端点。
  const isDoubao = p.id.toLowerCase().includes('doubao');
  // 是否启用 TTS id 下拉：豆包厂商且选项已就绪
  const useDoubaoTtsSelect = isDoubao && !!doubaoTtsOptions;
  const ttsModels = getModelsOfKind(p, 'tts');
  const llmModels = getModelsOfKind(p, 'llm');
  const imageModels = getModelsOfKind(p, 'image');
  const videoModels = getModelsOfKind(p, 'video');

  /** 已配置的敏感字段徽标（脱敏值与 configured 标记由后端 GET 提供） */
  const configuredBadge = (field: string, raw: string | undefined) => {
    const v = raw ?? '';
    if (!v.startsWith('***')) return null;
    return (
      <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] bg-brand-500/10 text-brand-300 border border-brand-500/20">
        <span className="w-1 h-1 rounded-full bg-brand-400" />
        已配置（{v}）
      </span>
    );
  };

  const secretField = (
    field: 'api_key' | 'secret' | 'app_id',
    title: string,
    placeholder: string,
    hint?: string,
  ) => {
    const val = (p[field] as string) ?? '';
    const wasConfigured = !!p[`${field}_configured`];
    return (
      <div>
        <div className="text-[11px] text-ink-500 mb-1 flex items-center gap-2 flex-wrap">
          <span>{title}</span>
          {configuredBadge(field, val)}
        </div>
        <SecretInput
          value={val}
          onChange={v => onUpdateProvider(pIdx, { [field]: v } as Partial<ProviderConfig>)}
          placeholder={placeholder}
          visible={isSecretShown(field)}
          onToggleVisible={() => onToggleSecret(field)}
        />
        {hint && <div className="text-[10px] text-ink-500 mt-1">{hint}</div>}
        {!val && wasConfigured && (
          <div className="text-[10px] text-amber-300 mt-1">已清空，保存后该值会被移除</div>
        )}
      </div>
    );
  };

  const endpointField = (
    field: 'tts_v3_endpoint',
    title: string,
    placeholder: string,
  ) => (
    <div>
      <div className="text-[11px] text-ink-500 mb-1">{title}</div>
      <input
        type="text"
        value={(p[field] as string) ?? ''}
        onChange={e => onUpdateProvider(pIdx, { [field]: e.target.value } as Partial<ProviderConfig>)}
        placeholder={placeholder}
        spellCheck={false}
        className="input-base w-full font-mono !text-xs"
      />
      <div className="text-[10px] text-ink-500 mt-1">可填 path（以 / 开头，自动拼 base_url）或完整 URL</div>
    </div>
  );

  return (
    <div
      className={`relative rounded-lg border overflow-hidden transition-colors ${
        p.enabled
          ? 'border-brand-500/40 bg-brand-500/[0.03]'
          : 'border-ink-300/70 bg-ink-200 opacity-90'
      }`}
    >
      {/* 卡片左侧启用状态条（颜色条） */}
      <div
        aria-hidden
        className={`absolute left-0 top-0 bottom-0 w-1 transition-colors ${
          p.enabled ? 'bg-brand-500' : 'bg-white/[0.06]'
        }`}
      />
      {/* 卡片头 */}
      <div className={`pl-5 pr-4 py-3 flex items-center gap-3 border-b border-white/[0.04] transition-colors ${
        p.enabled ? '' : 'bg-white/[0.015]'
      }`}>
        <div className="flex items-center gap-2 flex-1 min-w-0">
          <input
            value={p.label}
            onChange={e => onUpdateProvider(pIdx, { label: e.target.value })}
            className={`bg-transparent text-sm font-semibold outline-none border-b border-transparent focus:border-brand-500/50 min-w-0 flex-1 ${
              p.enabled ? 'text-white' : 'text-ink-500'
            }`}
            placeholder="厂商名（如 MiniMax、火山引擎）"
          />
          <input
            value={p.id}
            onChange={e => onUpdateProvider(pIdx, {
              id: e.target.value.replace(/[^a-z0-9_-]/gi, '_').toLowerCase(),
            })}
            className="bg-transparent text-[11px] text-ink-500 font-mono outline-none border-b border-transparent focus:border-brand-500/50 w-32"
            placeholder="id"
            spellCheck={false}
          />
        </div>
        {/* 启用开关（高对比度 + 文字徽标） */}
        <ToggleSwitch
          enabled={p.enabled}
          onChange={next => onUpdateProvider(pIdx, { enabled: next })}
        />
        <button
          onClick={() => onRemove(pIdx)}
          className="w-7 h-7 grid place-items-center rounded-md text-ink-500 hover:text-rose-300 hover:bg-rose-500/10 transition-colors shrink-0"
          title="删除该厂商"
        >
          <Icon name="trash" size={13} />
        </button>
      </div>

      {/* 凭据 + Base URL */}
      <div className="p-4 grid gap-3 md:grid-cols-2">
        {secretField('api_key', 'API Key（TTS 与 LLM 共用）', 'sk-...')}
        <div>
          <div className="text-[11px] text-ink-500 mb-1">Base URL</div>
          <input
            type="text"
            value={p.base_url}
            onChange={e => onUpdateProvider(pIdx, { base_url: e.target.value })}
            placeholder="https://api.example.com/v1"
            className="input-base w-full font-mono !text-xs"
          />
        </div>
        {isDoubao && (<>
          {secretField(
            'secret', '豆包 SK（Secret Key）', '与 AK 配套的 SK',
            '旧版控制台：APP_ID 为纯数字时才作为鉴权依据',
          )}
          {secretField(
            'app_id', '豆包 APP_ID', '纯数字 APP_ID',
            '纯数字 → 走旧版鉴权（X-Api-App-Id / X-Api-Access-Key）',
          )}
          {endpointField('tts_v3_endpoint', 'TTS v3 端点', '/api/v3/tts/unidirectional')}
        </>)}
      </div>

      {/* 模型列表 */}
      <div className="px-4 pb-4 space-y-3">
        <ModelSection
          title="语音模型（TTS）"
          icon={<MicIcon />}
          accent="text-brand-300 bg-brand-500/10 border-brand-500/20"
          models={ttsModels}
          onAdd={() => onAddModel(pIdx, 'tts')}
          onUpdate={(globalMIdx, patch) => onUpdateModel(pIdx, globalMIdx, patch)}
          onRemove={(mIdxInSection) => {
            // 找到全局索引
            const m = ttsModels[mIdxInSection];
            const gIdx = p.models.indexOf(m);
            onRemoveModel(pIdx, gIdx);
          }}
          allModels={p.models}
          idAsSelect={useDoubaoTtsSelect}
          selectOptions={useDoubaoTtsSelect ? doubaoTtsOptions : undefined}
        />
        <ModelSection
          title="语言模型（LLM）"
          icon={<BrainIcon />}
          accent="text-amber-300 bg-amber-500/10 border-amber-500/20"
          models={llmModels}
          onAdd={() => onAddModel(pIdx, 'llm')}
          onUpdate={(globalMIdx, patch) => onUpdateModel(pIdx, globalMIdx, patch)}
          onRemove={(mIdxInSection) => {
            const m = llmModels[mIdxInSection];
            const gIdx = p.models.indexOf(m);
            onRemoveModel(pIdx, gIdx);
          }}
          allModels={p.models}
          showThinking
        />
        <ModelSection
          title="图片模型（MiniMax 官方接口或兼容 /images/generations）"
          icon={<BrainIcon />}
          accent="text-cyan-300 bg-cyan-500/10 border-cyan-500/20"
          models={imageModels}
          onAdd={() => onAddModel(pIdx, 'image')}
          onUpdate={(globalMIdx, patch) => onUpdateModel(pIdx, globalMIdx, patch)}
          onRemove={(mIdxInSection) => {
            const m = imageModels[mIdxInSection];
            onRemoveModel(pIdx, p.models.indexOf(m));
          }}
          allModels={p.models}
        />
        <ModelSection
          title="视频模型（AI 漫剧用；OpenAI 兼容 /videos 草案）"
          icon={<FilmIcon />}
          accent="text-violet-300 bg-violet-500/10 border-violet-500/20"
          models={videoModels}
          onAdd={() => onAddModel(pIdx, 'video')}
          onUpdate={(globalMIdx, patch) => onUpdateModel(pIdx, globalMIdx, patch)}
          onRemove={(mIdxInSection) => {
            const m = videoModels[mIdxInSection];
            onRemoveModel(pIdx, p.models.indexOf(m));
          }}
          allModels={p.models}
        />
      </div>
    </div>
  );
}

// =====================================================================
// 子组件：激活选择器
// =====================================================================
function ActiveSelector({
  kind, icon, label, providers, value, onChange, hint,
}: {
  kind: ModelKind;
  icon: React.ReactNode;
  label: string;
  providers: ProviderConfig[];
  value: ActiveModel;
  onChange: (provider_id: string | null, model_id: string | null) => void;
  /** 底部补充说明（如「未激活时降级」） */
  hint?: string;
}) {
  const pid = value?.provider_id ?? null;
  const mid = value?.model_id ?? null;
  const curProv = providers.find(p => p.id === pid) ?? null;
  const curModels = curProv ? curProv.models.filter(m => m.kind === kind) : [];
  const curModel = curModels.find(m => m.id === mid) ?? null;

  return (
    <div className="rounded-md border border-ink-300/70 p-3 bg-ink-100">
      <div className="flex items-center gap-2 text-[11px] text-ink-500 mb-2">
        <span className="w-5 h-5 grid place-items-center rounded bg-white/[0.04] border border-white/[0.04]">{icon}</span>
        {label}
      </div>
      <div className="grid grid-cols-[1fr_1.4fr] gap-2">
        <select
          value={pid ?? ''}
          onChange={e => {
            const npid = e.target.value || null;
            onChange(npid, null);
          }}
          className="input-base !py-1.5 !text-xs"
        >
          <option value="">（未选择）</option>
          {providers.map(p => (
            <option key={p.id} value={p.id}>{p.label}</option>
          ))}
        </select>
        <select
          value={mid ?? ''}
          onChange={e => onChange(pid, e.target.value || null)}
          disabled={!pid}
          className="input-base !py-1.5 !text-xs disabled:opacity-40"
        >
          <option value="">（未选择）</option>
          {curModels.map(m => (
            <option key={m.id} value={m.id}>{m.label} ({m.id})</option>
          ))}
        </select>
      </div>
      {curProv && curModel && (
        <div className="mt-2 text-[11px] text-ink-500 truncate">
          当前：<span className="text-ink-700">{curProv.label}</span> / <span className="text-ink-700 font-mono">{curModel.id}</span>
        </div>
      )}
      {providers.length === 0 && (
        <div className="mt-2 text-[11px] text-amber-300">
          暂无可用 {kind === 'video' ? '视频' : kind.toUpperCase()} 厂商：请在下方启用至少一个厂商并添加 {kind === 'video' ? '视频' : kind} 模型
        </div>
      )}
      {hint && <div className="mt-1.5 text-[10.5px] text-ink-500 leading-relaxed">{hint}</div>}
    </div>
  );
}

// =====================================================================
// 子组件：模型列表段
// =====================================================================
function ModelSection({
  title, icon, accent, models, onAdd, onUpdate, onRemove, allModels,
  idAsSelect, selectOptions, showThinking,
}: {
  title: string;
  icon: React.ReactNode;
  accent: string;
  models: ProviderModel[];
  onAdd: () => void;
  onUpdate: (globalIdx: number, patch: Partial<ProviderModel>) => void;
  onRemove: (idxInThisList: number) => void;
  allModels: ProviderModel[];
  /** 模型 id 用 <select> 而非 <input>。仅在已知枚举（如豆包 TTS）时启用。 */
  idAsSelect?: boolean;
  selectOptions?: { id: string; label: string; description: string }[];
  /** 显示「思考模式」开关（仅 LLM 段启用；默认关闭）。 */
  showThinking?: boolean;
}) {
  return (
    <div className="rounded-md border border-ink-300/70 overflow-hidden">
      <div className="px-3 py-1.5 bg-white/[0.02] border-b border-ink-300/70 flex items-center gap-2">
        <span className={`w-5 h-5 grid place-items-center rounded border ${accent}`}>{icon}</span>
        <span className="text-[11px] font-semibold text-white">{title}</span>
        <span className="text-[11px] text-ink-500">· {models.length} 个</span>
        <div className="flex-1" />
        <button onClick={onAdd} className="text-[11px] text-ink-500 hover:text-brand-300 inline-flex items-center gap-1">
          <Icon name="plus" size={11} /> 添加
        </button>
      </div>
      <div className="divide-y divide-white/[0.04]">
        {models.length === 0 && (
          <div className="px-3 py-2 text-[11px] text-ink-500">暂无，点击右上「添加」</div>
        )}
        {models.map((m, idx) => {
          const globalIdx = allModels.indexOf(m);
          // key 用全局下标而非模型 id：id 正在被编辑时若 key 跟随变化会卸载重建、输入框失焦
          return (
            <div key={globalIdx} className={`px-3 py-2 grid ${showThinking ? 'grid-cols-[1fr_1fr_auto_auto]' : 'grid-cols-[1fr_1fr_auto]'} gap-2 items-center`}>
              <input
                value={m.label}
                onChange={e => onUpdate(globalIdx, { label: e.target.value })}
                placeholder="模型显示名"
                className="input-base !py-1 !text-xs"
              />
              {idAsSelect && selectOptions ? (
                <select
                  value={m.id}
                  onChange={e => onUpdate(globalIdx, { id: e.target.value })}
                  className="input-base !py-1 !text-xs font-mono"
                  title={selectOptions.find(o => o.id === m.id)?.description ?? m.id}
                >
                  {selectOptions.map(o => (
                    <option key={o.id} value={o.id} title={o.description}>
                      {o.id}（{o.label}）
                    </option>
                  ))}
                </select>
              ) : (
                <input
                  value={m.id}
                  onChange={e => onUpdate(globalIdx, { id: e.target.value })}
                  placeholder="model-id（如 speech-01、M3）"
                  className="input-base !py-1 !text-xs font-mono"
                  spellCheck={false}
                />
              )}
              {showThinking && (
                <button
                  type="button"
                  onClick={() => onUpdate(globalIdx, { thinking: !m.thinking })}
                  className={`text-[10px] px-2 py-1 rounded border whitespace-nowrap transition-colors ${
                    m.thinking
                      ? 'border-amber-400/50 text-amber-200 bg-amber-500/15'
                      : 'border-white/15 text-ink-400 bg-white/[0.04] hover:text-ink-200'
                  }`}
                  title="思考模式（默认关闭；关闭更稳更快，开启会更慢更耗 token）"
                >
                  {m.thinking ? '思考·开' : '思考·关'}
                </button>
              )}
              <button
                onClick={() => onRemove(idx)}
                className="w-6 h-6 grid place-items-center text-ink-500 hover:text-rose-300"
                title="删除"
              >
                ×
              </button>
            </div>
          );
        })}
      </div>
    </div>
  );
}
