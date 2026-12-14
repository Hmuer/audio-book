'use client';

import { shotLanguageChips, type ShotChip } from '@/lib/drama';

/* ============================================================
   P0 · 分镜行镜头语言只读 chip（景别｜站位｜视线→方向｜镜头接触）
   规范：design.md §4.3 / §5 —— 10.5px 字、4px 圆角、语义色仅辅助；
   行高 47px 由使用方（表格行）保证。
   严格只读：纯展示，无 onClick / 无输入控件，点击不触发任何编辑。
   ============================================================ */

/** 景别颜色深浅：特写最深 → 远景最浅（用 ink 透明度表达，不用语义色） */
function sizeShade(order: number | null): { background: string; color: string; border: string } {
  if (order == null) {
    return {
      background: 'rgb(var(--ink-200))',
      color: 'rgb(var(--ink-500))',
      border: 'rgb(var(--ink-300))',
    };
  }
  // 0(特写) → 0.22 alpha，4(远景) → 0.08 alpha
  const alpha = [0.22, 0.18, 0.14, 0.11, 0.08][Math.min(4, Math.max(0, order))];
  return {
    background: `rgba(var(--brand-600),${alpha})`,
    color: 'rgb(var(--ink-700))',
    border: 'rgba(var(--brand-400),0.3)',
  };
}

export default function DramaShotChips({ shot }: { shot: Record<string, any> }) {
  const chips = shotLanguageChips(shot);
  return (
    <div className="flex items-center gap-1 flex-nowrap overflow-hidden" aria-label="镜头语言（只读）">
      {chips.map((c: ShotChip) => {
        const shade = c.key === 'shot_size' ? sizeShade(c.sizeOrder) : null;
        const style = c.emphasis
          ? {
              // 接触类：语义色仅作辅助（描边 + 文字），不抢主信息
              background: 'rgba(var(--status-warn-bg),0.12)',
              color: 'rgb(var(--status-warn-fg))',
              border: '1px solid rgba(var(--status-warn-bg),0.35)',
            }
          : {
              background: shade ? shade.background : 'rgb(var(--ink-200))',
              color: c.unknown ? 'rgb(var(--ink-500))' : (shade ? shade.color : 'rgb(var(--ink-700))'),
              border: `1px solid ${shade ? shade.border : 'rgb(var(--ink-300))'}`,
            };
        return (
          <span
            key={c.key}
            className="inline-flex items-center gap-0.5 shrink-0 whitespace-nowrap select-none"
            style={{
              height: 18,
              padding: '0 5px',
              fontSize: '10.5px',
              lineHeight: '18px',
              borderRadius: 'var(--radius-xs)', // 4px
              ...style,
            }}
            title={`${c.dim}：${c.value}${c.unknown ? '（后端未提供）' : ''}`}
          >
            {/* 维度名只在「视线」上显式写出（design.md 示例：视线→画外左）；
                景别/站位/接触按顺序读，省宽度避免窄屏横向溢出 */}
            {c.key === 'eyeline' && <span className="text-ink-500">{c.dim}</span>}
            {c.arrow && <span aria-hidden>{c.arrow}</span>}
            <span>{c.value}</span>
          </span>
        );
      })}
    </div>
  );
}
