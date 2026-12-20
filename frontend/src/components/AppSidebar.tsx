'use client';

import { useState } from 'react';
import { useAuth } from '@/components/AuthContext';
import { ChangePasswordModal } from './UserMenu';
import { formatDate } from '@/lib/time';

// ================= 类型 =================
type MenuItem = {
  key: string;
  label: string;
  icon: string;   // SVG / 内联图标名，不再使用 emoji
  href: string;
  disabled?: boolean;
  badge?: number | string;
};

type Module = {
  key: string;
  label: string;
  icon: string;
  href?: string;
  children?: MenuItem[];
  disabled?: boolean;
};

// ================= 菜单数据 =================
// 音色库是跨内容类型共享的资源（AI 有声书 / 科技前沿日报都用它），
// 因此从「AI有声书」的二级菜单上移为系统级一级菜单。
// 「灵感」是创作起点（选题 → 小说/漫剧），放在 AI小说创作 之前。
const MODULES: Module[] = [
  { key: 'inspiration', label: '灵感',       icon: 'sparkles', href: '#/inspiration' },
  // W387：需求地图已并入灵感页的「需求地图」标签，不再是独立一级菜单
  { key: 'novel',      label: 'AI小说创作', icon: 'pen',     href: '#/novel' },
  { key: 'audiobooks', label: 'AI有声书',   icon: 'speaker', href: '#/audiobooks' },
  { key: 'comic',      label: 'AI漫剧',     icon: 'palette', href: '#/drama' },
  { key: 'drama',      label: 'AI短剧',     icon: 'clapper', disabled: true },
  { key: 'daily',      label: '科技前沿日报', icon: 'news',    href: '#/daily' },
];

const VOICES_ITEM: MenuItem = {
  key: 'voices', label: '音色库', icon: 'mic', href: '#/voices',
};

const SETTINGS_ITEM: MenuItem = {
  key: 'settings', label: '设置', icon: 'cog', href: '#/settings',
};

// 所有拥有独立菜单项的路径（去掉 # 前缀）。
// 用于消歧：currentPath 精确命中其中某项时，仅有那一项激活。
const EXACT_NAV_PATHS: Set<string> = new Set<string>(
  [SETTINGS_ITEM.href, VOICES_ITEM.href, '#/daily', '#/audiobooks', '#/novel', '#/inspiration', '#/drama']
    .map(h => h.replace(/^#/, ''))
);

// Edtech 工具化：分区标题使用中文简洁标签
const SECTION_LABEL_WORKSPACE = '创作中心';
const SECTION_LABEL_SYSTEM    = '系统';

interface Props {
  currentPath: string;
}

// ================= 组件 =================
export default function AppSidebar({ currentPath }: Props) {
  const { user, logout } = useAuth();
  const [userMenuOpen, setUserMenuOpen] = useState(false);
  const [pwdModal, setPwdModal] = useState(false);

  // 一级菜单折叠状态：有子菜单的模块默认展开当前激活的，其余折叠
  const [expandedKeys, setExpandedKeys] = useState<Set<string>>(() => {
    const keys = new Set<string>();
    for (const m of MODULES) {
      if (m.children?.some(c => {
        const p = c.href.replace(/^#/, '');
        if (typeof window === 'undefined') return false;
        const current = window.location.hash.replace(/^#/, '');
        return current === p || current.startsWith(p + '/');
      })) {
        keys.add(m.key);
      }
    }
    return keys;
  });

  const toggleExpand = (key: string) => {
    setExpandedKeys(prev => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  if (!user) return null;

  const isPathActive = (href: string) => {
    const path = href.replace(/^#/, '');
    if (path === currentPath) return true;
    // W387：旧地址 #/demand-map 已并入灵感页的「需求地图」标签，侧栏仍高亮「灵感」
    if (path === '/inspiration' && currentPath === '/demand-map') return true;
    // 前缀匹配仅用于详情页等更深路径（如 /audiobooks/:id → 我的有声书）。
    // 若 currentPath 精确命中了另一个菜单项（如 /audiobooks/voices → 音色库），
    // 则短前缀项（我的有声书）不得激活，避免两项同时高亮。
    if (currentPath.startsWith(path + '/')) {
      const exactHit = EXACT_NAV_PATHS.has(currentPath);
      return !exactHit;
    }
    return false;
  };
  const isModuleActive = (m: Module) => {
    if (m.href && isPathActive(m.href)) return true;
    if (m.children?.some(c => isPathActive(c.href))) return true;
    return false;
  };

  return (
    <>
      <aside
        className="hidden md:flex flex-col w-[244px] shrink-0 h-screen sticky top-0 border-r border-ink-300/70"
        style={{
          background: 'rgb(var(--ink-50))',
        }}
      >
        {/* ============ 品牌区 ============ */}
        <div className="px-5 pt-6 pb-4">
          <div className="flex items-center gap-3">
            <BrandLogo />
            <div className="min-w-0">
              <div className="text-[15px] font-semibold text-white tracking-tight leading-none">阿布</div>
              <div className="mt-1 text-[11px] text-ink-500 leading-none">AI 内容创作平台</div>
            </div>
          </div>
        </div>

        {/* ============ 菜单主体 ============ */}
        <nav className="flex-1 px-3 pb-4 overflow-y-auto space-y-7">
          <div className="space-y-1">
            <SectionLabel label={SECTION_LABEL_WORKSPACE} />
            {MODULES.map((m) => (
              <ModuleNav
                key={m.key}
                m={m}
                moduleActive={isModuleActive(m)}
                pathActive={isPathActive}
                expanded={expandedKeys.has(m.key)}
                onToggleExpand={() => toggleExpand(m.key)}
              />
            ))}
          </div>

          <div className="space-y-1">
            <SectionLabel label={SECTION_LABEL_SYSTEM} />
            <TopLevelLink
              item={VOICES_ITEM}
              active={isPathActive(VOICES_ITEM.href)}
            />
            <TopLevelLink
              item={SETTINGS_ITEM}
              active={isPathActive(SETTINGS_ITEM.href)}
            />
          </div>
        </nav>

        {/* ============ 底部用户菜单 ============ */}
        <div className="border-t border-ink-300/70 px-3 py-3">
          <div className="relative">
            <button
              onClick={() => setUserMenuOpen((o) => !o)}
              className="w-full flex items-center gap-3 px-2.5 py-2
                hover:bg-ink-200 transition-all group"
              style={{ borderRadius: 'var(--radius-sm)' }}
            >
              <Avatar username={user.username} />
              <div className="min-w-0 flex-1 text-left">
                <div className="text-[13px] font-medium text-white truncate">
                  {user.username}
                </div>
                <div className="text-[11px] text-ink-500 truncate">
                  {user.created_at
                    ? `加入于 ${formatDate(user.created_at)}`
                    : ''}
                </div>
              </div>
              <svg
                width="14" height="14" viewBox="0 0 24 24" fill="none"
                stroke="currentColor" strokeWidth="2.2"
                strokeLinecap="round" strokeLinejoin="round"
                className={`text-ink-500 transition-transform duration-200 ${userMenuOpen ? 'rotate-180' : ''}`}
              >
                <polyline points="6 9 12 15 18 9" />
              </svg>
            </button>

            {userMenuOpen && (
              <div
                className="absolute left-0 right-0 bottom-[calc(100%+6px)] z-40
                  border border-ink-300/70 bg-ink-50
                  shadow-[0_16px_48px_-12px_rgba(0,0,0,0.75)] p-1.5 w-auto animate-fade-in"
                style={{ borderRadius: 'var(--radius-md)' }}
              >
                <MenuItemButton
                  label="修改密码"
                  icon="lock"
                  onClick={() => { setPwdModal(true); setUserMenuOpen(false); }}
                />
                <MenuItemButton
                  label="退出登录"
                  icon="logout"
                  danger
                  onClick={() => { logout(); setUserMenuOpen(false); }}
                />
              </div>
            )}
          </div>
        </div>
      </aside>

      {pwdModal && <ChangePasswordModal onClose={() => setPwdModal(false)} />}
    </>
  );
}

// ================= 子组件 =================
function SectionLabel({ label }: { label: string }) {
  // Edtech：简单中文分区标题 · 不做 uppercase / tracking 装饰
  return (
    <div className="px-3 pt-1 pb-2 flex items-center select-none">
      <span className="text-[11px] text-ink-500 font-medium">{label}</span>
    </div>
  );
}

function ModuleNav({
  m, moduleActive, pathActive, expanded, onToggleExpand,
}: {
  m: Module;
  moduleActive: boolean;
  pathActive: (href: string) => boolean;
  expanded: boolean;
  onToggleExpand: () => void;
}) {
  const hasChildren = !!m.children && !m.disabled;

  const headerClass = [
    'group relative flex items-center gap-2.5 px-3 h-[40px] text-[14px] font-medium transition-all',
    m.disabled
      ? 'text-ink-500 cursor-not-allowed'
      : moduleActive
        ? 'text-white bg-brand-600'
        : 'text-ink-600 hover:text-ink-900 hover:bg-ink-200',
  ].join(' ');

  const headerInner = (
    <>
      <IconCell icon={m.icon} active={!m.disabled && moduleActive} disabled={m.disabled} />
      <span className="flex-1">{m.label}</span>
      {m.disabled && <ComingSoonBadge />}
      {hasChildren && (
        <Chevron
          open={expanded}
          className={!m.disabled && moduleActive ? 'text-ink-700' : 'text-ink-500 group-hover:text-ink-600'}
        />
      )}
    </>
  );

  const headerEl = hasChildren ? (
    <button
      type="button"
      onClick={onToggleExpand}
      aria-expanded={expanded}
      className={headerClass + ' w-full text-left'}
      style={{ borderRadius: 'var(--radius-sm)' }}
    >
      {headerInner}
    </button>
  ) : m.href && !m.disabled ? (
    <a href={m.href} className={headerClass} style={{ borderRadius: 'var(--radius-sm)' }}>
      {headerInner}
    </a>
  ) : (
    <div className={headerClass} style={{ borderRadius: 'var(--radius-sm)' }}>
      {headerInner}
    </div>
  );

  return (
    <div>
      {headerEl}

      {/* 二级菜单：Edtech 风格 — 缩进 14px，激活=实心 indigo */}
              {hasChildren && (
        <div
          className="overflow-hidden transition-all duration-200 ease-out"
          style={{
            maxHeight: expanded ? 240 : 0,
            opacity: expanded ? 1 : 0,
            marginTop: expanded ? 4 : 0,
          }}
        >
          <div className="ml-[14px] py-1 space-y-0.5">
            {m.children!.map((c) => {
              const active = pathActive(c.href);
              return (
                <a
                  key={c.key}
                  href={c.href}
                  className={[
                    'relative flex items-center gap-2 px-2.5 h-[34px] text-[13px] transition-all',
                    active
                      ? 'text-white bg-brand-600'
                      : 'text-ink-600 hover:text-ink-900 hover:bg-ink-200',
                  ].join(' ')}
                  style={{ borderRadius: 'var(--radius-xs)' }}
                >
                  <MenuIcon
                    name={c.icon}
                    size={14}
                    className={`shrink-0 ${active ? 'text-white' : 'text-ink-600'}`}
                  />
                  <span className="flex-1">{c.label}</span>
                  {c.badge != null && typeof c.badge !== 'undefined' && (
                    <span className="text-[11px] text-ink-500 tabular-nums">{c.badge}</span>
                  )}
                </a>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
}

function TopLevelLink({ item, active }: { item: MenuItem; active: boolean }) {
  return (
    <a
      href={item.href}
      className={[
        'group relative flex items-center gap-2.5 px-3 h-[40px] text-[14px] font-medium transition-all',
        active
          ? 'text-white bg-brand-600'
          : 'text-ink-600 hover:text-ink-900 hover:bg-ink-200',
      ].join(' ')}
      style={{ borderRadius: 'var(--radius-sm)' }}
    >
      <IconCell icon={item.icon} active={active} />
      <span className="flex-1">{item.label}</span>
    </a>
  );
}

function IconCell({
  icon, active, disabled,
}: { icon: string; active: boolean; disabled?: boolean }) {
  return (
    <span
      className={`shrink-0 grid place-items-center w-5 transition-colors
        ${active ? 'text-white' : disabled ? 'text-ink-500' : 'text-ink-600 group-hover:text-ink-700'}`}
    >
      <MenuIcon name={icon} size={17} />
    </span>
  );
}

function Chevron({
  open, className = '',
}: { open: boolean; className?: string }) {
  return (
    <svg
      width="14" height="14" viewBox="0 0 24 24" fill="none"
      stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round"
      className={`transition-transform duration-200 ${open ? 'rotate-90' : ''} ${className}`}
    >
      <polyline points="9 18 15 12 9 6" />
    </svg>
  );
}

function ComingSoonBadge() {
  // Edtech：冷灰「即将上线」小标签
  return (
    <span
      className="text-[11px] px-1.5 py-0.5 font-medium"
      style={{
        borderRadius: 'var(--radius-xs)',
        background: 'rgba(var(--ink-300), 0.55)',
        color: 'rgb(var(--ink-600))',
        border: '1px solid rgba(var(--ink-400), 0.55)',
      }}
    >
      即将上线
    </span>
  );
}

function Avatar({ username }: { username: string }) {
  const initial = (username || 'A').slice(0, 1).toUpperCase();
  return (
    <div
      className="w-9 h-9 grid place-items-center shrink-0 text-[13px] font-bold text-white"
      style={{
        borderRadius: 'var(--radius-sm)',
        backgroundImage:
          'linear-gradient(180deg, rgba(var(--color-white), 0.14) 0%, rgba(var(--color-white), 0) 45%), linear-gradient(135deg, rgb(var(--brand-500)) 0%, rgb(var(--brand-700)) 100%)',
        boxShadow: '0 0 0 1px rgba(var(--brand-400), 0.35), 0 8px 16px -8px rgba(var(--brand-600), 0.5)',
      }}
    >
      {initial}
    </div>
  );
}

function BrandLogo() {
  // Edtech：纯 indigo-600 实心 logo · 无渐变装饰
  return (
    <div
      className="w-9 h-9 grid place-items-center shrink-0 relative"
      style={{
        borderRadius: 'var(--radius-md)',
        background: 'rgb(var(--brand-600))',
        boxShadow: '0 0 0 1px rgba(var(--brand-500), 0.4), 0 10px 20px -10px rgba(var(--brand-600), 0.6)',
      }}
    >
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" className="text-white">
        <g stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round">
          <rect x="4"  y="14" width="2.2" height="6"  rx="1.1" />
          <rect x="8"  y="10" width="2.2" height="10" rx="1.1" />
          <rect x="12" y="5"  width="2.2" height="15" rx="1.1" />
          <rect x="16" y="9"  width="2.2" height="11" rx="1.1" />
          <rect x="20" y="13" width="2.2" height="7"  rx="1.1" />
        </g>
      </svg>
    </div>
  );
}

// ================= 内联 SVG 图标（Edtech · 线性，无 emoji） =================
function MenuIcon({ name, size = 16, className = '' }: { name: string; size?: number; className?: string }) {
  const common = {
    width: size, height: size, viewBox: '0 0 24 24', fill: 'none',
    stroke: 'currentColor', strokeWidth: 1.9,
    strokeLinecap: 'round' as const, strokeLinejoin: 'round' as const,
    className,
  };
  switch (name) {
    case 'speaker':
      return (<svg {...common}><path d="M11 5L6 9H3v6h3l5 4V5z"/><path d="M15.54 8.46a5 5 0 010 7.07"/><path d="M19.07 4.93a10 10 0 010 14.14"/></svg>);
    case 'book':
      return (<svg {...common}><path d="M4 4h10a4 4 0 014 4v12H8a4 4 0 01-4-4V4z"/><path d="M4 16a4 4 0 014-4h10"/></svg>);
    case 'news':
      return (<svg {...common}><path d="M4 22h16a2 2 0 002-2V4a2 2 0 00-2-2H8a2 2 0 00-2 2v16a2 2 0 01-2 2zm0 0a2 2 0 01-2-2v-9c0-1.1.9-2 2-2h2"/><path d="M18 14h-8"/><path d="M15 18h-5"/><path d="M10 6h8v4h-8V6z"/></svg>);
    case 'mic':
      return (<svg {...common}><rect x="9" y="3" width="6" height="12" rx="3"/><path d="M5 11a7 7 0 0014 0"/><path d="M12 18v3"/></svg>);
    case 'pen':
      return (<svg {...common}><path d="M12 19l7-7 3 3-7 7-3-3z"/><path d="M18 13l-1.5-7.5L2 2l3.5 14.5L13 18l5-5z"/><path d="M2 2l7.586 7.586"/><circle cx="11" cy="11" r="2"/></svg>);
    case 'clapper':
      return (<svg {...common}><path d="M3 8l2-2 4 2 4-2 4 2 4-2v12H3z"/><path d="M3 8v12h18V8"/></svg>);
    case 'sparkles':
      // 灵感：四角星主体 + 两粒小星（线性、无 emoji，与现有图标同风格）
      return (<svg {...common}><path d="M12 3.5l1.7 5a2 2 0 001.2 1.2l5 1.7-5 1.7a2 2 0 00-1.2 1.2l-1.7 5-1.7-5a2 2 0 00-1.2-1.2l-5-1.7 5-1.7a2 2 0 001.2-1.2l1.7-5z"/><path d="M19 3v3"/><path d="M20.5 4.5h-3"/><path d="M5 17v2.5"/><path d="M6.25 18.25H3.75"/></svg>);
    case 'palette':
      return (<svg {...common}><circle cx="13.5" cy="6.5" r="1.5"/><circle cx="17.5" cy="10.5" r="1.5"/><circle cx="8.5" cy="7.5" r="1.5"/><circle cx="6.5" cy="12.5" r="1.5"/><path d="M12 22a10 10 0 110-20 8 8 0 015.3 14A4 4 0 0015 22h-3z"/></svg>);
    case 'cog':
      return (<svg {...common}><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 00.3 1.8l.1.1a2 2 0 11-2.8 2.8l-.1-.1a1.7 1.7 0 00-1.8-.3 1.7 1.7 0 00-1 1.5V21a2 2 0 01-4 0v-.1A1.7 1.7 0 009 19.4a1.7 1.7 0 00-1.8.3l-.1.1a2 2 0 11-2.8-2.8l.1-.1a1.7 1.7 0 00.3-1.8 1.7 1.7 0 00-1.5-1H3a2 2 0 010-4h.1A1.7 1.7 0 004.6 9a1.7 1.7 0 00-.3-1.8l-.1-.1a2 2 0 112.8-2.8l.1.1a1.7 1.7 0 001.8.3H9a1.7 1.7 0 001-1.5V3a2 2 0 014 0v.1a1.7 1.7 0 001 1.5 1.7 1.7 0 001.8-.3l.1-.1a2 2 0 112.8 2.8l-.1.1a1.7 1.7 0 00-.3 1.8V9a1.7 1.7 0 001.5 1H21a2 2 0 010 4h-.1a1.7 1.7 0 00-1.5 1z"/></svg>);
    case 'map':
      // 需求地图：九宫格热力（外框 + 四格色块，线性无 emoji）
      return (<svg {...common}><rect x="3.5" y="3.5" width="17" height="17" rx="2"/><rect x="7" y="7" width="4" height="4" fill="currentColor" stroke="none"/><rect x="13" y="7" width="4" height="4" fill="currentColor" stroke="none" opacity="0.55"/><rect x="7" y="13" width="4" height="4" fill="currentColor" stroke="none" opacity="0.55"/><rect x="13" y="13" width="4" height="4" fill="currentColor" stroke="none" opacity="0.25"/></svg>);
    case 'lock':
      return (<svg {...common}><rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 018 0v4"/></svg>);
    case 'logout':
      return (<svg {...common}><path d="M9 21H5a2 2 0 01-2-2V5a2 2 0 012-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" y1="12" x2="9" y2="12"/></svg>);
    default:
      return (<svg {...common}><rect x="4" y="4" width="16" height="16" rx="2"/></svg>);
  }
}

function MenuItemButton({
  label, icon, danger, onClick,
}: {
  label: string;
  icon: string;
  danger?: boolean;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={`w-full flex items-center gap-2.5 px-3 h-10 text-[13px] transition-all
        ${danger
          ? 'text-rose-200/90 hover:bg-rose-500/10 hover:text-rose-100'
          : 'text-ink-700 hover:bg-ink-200 hover:text-ink-900'}`}
      style={{ borderRadius: 'var(--radius-xs)' }}
    >
      <span className="w-6 h-6 grid place-items-center bg-ink-200" style={{ borderRadius: 'var(--radius-xs)' }}>
        <MenuIcon name={icon} size={14} />
      </span>
      <span className="flex-1 text-left">{label}</span>
    </button>
  );
}
