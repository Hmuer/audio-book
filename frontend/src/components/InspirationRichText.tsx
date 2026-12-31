'use client';

import {
  slotChipLabel, slotRequirementText, splitPlaceholderText,
  type LedgerMap, type NameSlotSpec,
} from '@/lib/placeholder';
import { stripHtmlTags } from '@/lib/inspiration';
import type { SlotAnchor } from '@/components/NameSlotPopover';

/* W400：把详情文本里的 {{KINDn}} 渲染成 chip。
   - 已解析（ledger 有 name）→ 实名 chip；
   - 未解析 → 虚线 chip + 语义标签（主角·女·古风），tooltip 显示槽位与要求；
   - 旧条目（name_slots=null）调用方传 enabled=false，原样返回文本，不解析。
   点击 chip 由外层打开 NameSlotPopover（portal 渲染在弹层组件里）。 */

export interface PlaceholderRenderContext {
  enabled: boolean;
  slots: NameSlotSpec[] | null;
  ledgerMap: LedgerMap;
  onOpenSlot: (spec: NameSlotSpec, anchor: SlotAnchor, narrow: boolean) => void;
}

export default function InspirationRichText({ text, ctx }: {
  text: unknown;
  ctx: PlaceholderRenderContext;
}) {
  // W454：旧库里有 <a>掌心</a> 之类的 HTML 残留，React 会原样显示标签，展示层先剥离。
  // 在切占位符之前剥离，保证 {{P1}} 等 token 仍走 chip 逻辑。
  const raw = stripHtmlTags(text);
  if (!raw) return null;
  if (!ctx.enabled || ctx.slots == null) return <>{raw}</>;

  const segments = splitPlaceholderText(raw, ctx.slots);
  return (
    <>
      {segments.map((seg, i) => {
        if (seg.type === 'text') return <span key={i}>{seg.text}</span>;
        const spec: NameSlotSpec = seg.spec || { slot: seg.slot, kind: seg.kind };
        const entry = ctx.ledgerMap[seg.slot] || null;
        const name = String(entry?.name ?? '').trim();
        const resolved = !!name;
        const label = resolved ? name : slotChipLabel(spec);
        const tooltip = resolved
          ? `已选：${name} · ${slotRequirementText(spec)} · 点击更换`
          : `${slotChipLabel(spec)} · ${slotRequirementText(spec)} · 点击起名`;
        return (
          <button
            key={i}
            type="button"
            data-name-chip
            data-slot={seg.slot}
            data-resolved={resolved ? 'true' : 'false'}
            title={tooltip}
            aria-label={tooltip}
            onClick={e => {
              e.stopPropagation();
              const rect = e.currentTarget.getBoundingClientRect();
              const anchor: SlotAnchor = {
                left: rect.left, top: rect.top, right: rect.right, bottom: rect.bottom,
                width: rect.width, height: rect.height,
              };
              const narrow = typeof window !== 'undefined' && window.innerWidth < 640;
              ctx.onOpenSlot(spec, anchor, narrow);
            }}
            className={`inline-flex max-w-full items-center gap-1 align-baseline mx-0.5 px-1.5 py-0.5 text-[11.5px] rounded transition-colors ${
              resolved ? 'text-white hover:brightness-110' : 'text-ink-600 hover:text-ink-900'
            }`}
            style={resolved
              ? { background: 'rgb(var(--brand-600))', border: '1px solid rgb(var(--brand-700))' }
              : { background: 'rgba(var(--status-muted-bg),0.10)', border: '1px dashed rgb(var(--ink-400))' }}
          >
            <span className="break-words">{label}</span>
          </button>
        );
      })}
    </>
  );
}
