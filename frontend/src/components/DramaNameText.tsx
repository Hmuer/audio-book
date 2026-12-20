'use client';

import { dramaNameChunks, type DramaNamesResp } from '@/lib/dramaNames';
import type { NameSlotSpec } from '@/lib/placeholder';
import { useDramaNames } from '@/lib/useDramaNames';

/**
 * 漫剧项目源字段里的 {{KINDn}} 渲染器（W405）。
 * - 已解析：实名实底 chip；
 * - 未解析 / names 未加载 / 读取失败：虚线占位 chip，文案用后端 label（待命名·主角（女·古风））或回退的语义标签；
 * - 非法/残留的花括号：待命名 chip，绝不把原始 {{...}} 显示给用户。
 * 非占位符文本原样输出，不额外包 DOM。
 */
export default function DramaNameText({ text, names, fallbackSlots, useLedgerNames }: {
  text: unknown;
  names?: DramaNamesResp | null;
  fallbackSlots?: NameSlotSpec[] | null;
  /** 显式开关：false 时 names_skipped / 跳过状态下一律只渲染占位 label，不用台账名 */
  useLedgerNames?: boolean;
}) {
  const chunks = dramaNameChunks(text, names, fallbackSlots, { useLedgerNames });
  if (!chunks.length) return null;
  return (
    <>
      {chunks.map((c, i) => {
        if (c.type === 'text') return <span key={i}>{c.text}</span>;
        const resolved = !!c.resolved;
        return (
          <span
            key={i}
            data-drama-name-chip
            data-slot={c.slot || undefined}
            data-resolved={resolved ? 'true' : 'false'}
            data-invalid={c.invalid ? 'true' : undefined}
            title={c.tooltip}
            aria-label={c.tooltip}
            className={`inline-flex max-w-full items-center align-baseline mx-0.5 px-1.5 py-0.5 text-[11.5px] rounded ${
              resolved ? 'text-white' : 'text-ink-600'
            }`}
            style={resolved
              ? { background: 'rgb(var(--brand-600))', border: '1px solid rgb(var(--brand-700))' }
              : { background: 'rgba(var(--status-muted-bg),0.10)', border: '1px dashed rgb(var(--ink-400))' }}
          >
            <span className="break-words">{c.label}</span>
          </span>
        );
      })}
    </>
  );
}

/**
 * 带自动加载的项目文本渲染：只在文本含 `{{` 时由调用方挂载（避免列表页为每个无占位符项目发请求）。
 * 同一 dramaId 的请求经 useDramaNames 缓存共享，失败回退占位 chip，不显示 `{{`。
 */
export function DramaProjectNameText({ dramaId, text, fallbackSlots, candidates = 0 }: {
  dramaId: string;
  text: unknown;
  fallbackSlots?: NameSlotSpec[] | null;
  candidates?: number;
}) {
  const { data } = useDramaNames(dramaId, { candidates });
  const useLedgerNames = !!data && !(data.skipped || data.names_skipped);
  return <DramaNameText text={text} names={data} fallbackSlots={fallbackSlots} useLedgerNames={useLedgerNames} />;
}
