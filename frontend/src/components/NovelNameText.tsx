'use client';

import { dramaNameChunks } from '@/lib/dramaNames';
import type { NovelNamesResp } from '@/lib/novelNames';
import type { NameSlotSpec } from '@/lib/placeholder';
import { useNovelNames } from '@/lib/useNovelNames';

/**
 * 小说任务文本里的 {{KINDn}} 渲染器（W408）。
 * 显式开关 useLedgerNames：
 * - true（普通态）：已解析→实名 chip；未解析/读取失败→占位 label chip；
 * - false（names_skipped=true）：一律只渲染 label，不显示台账名（正文将由模型自造名）；
 * - 非法/残留花括号→待命名 chip；任何情况下都不把原始 {{...}} 显示给用户。
 */
export default function NovelNameText({ text, names, fallbackSlots, useLedgerNames }: {
  text: unknown;
  names?: NovelNamesResp | null;
  fallbackSlots?: NameSlotSpec[] | null;
  useLedgerNames: boolean;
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
            data-novel-name-chip
            data-slot={c.slot || undefined}
            data-resolved={resolved ? 'true' : 'false'}
            data-invalid={c.invalid ? 'true' : undefined}
            data-use-ledger-names={useLedgerNames ? 'true' : 'false'}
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
 * 带自动加载的小说任务文本渲染（作品列表 / 页头等单点使用）。
 * useLedgerNames 显式按 names_skipped 开关：跳过时只显示 label。
 */
export function NovelJobNameText({ jobId, text, fallbackSlots }: {
  jobId: string;
  text: unknown;
  fallbackSlots?: NameSlotSpec[] | null;
}) {
  const { data } = useNovelNames(jobId, { candidates: 0 });
  const useLedgerNames = !(data?.skipped || data?.names_skipped);
  return <NovelNameText text={text} names={data} fallbackSlots={fallbackSlots} useLedgerNames={useLedgerNames} />;
}
