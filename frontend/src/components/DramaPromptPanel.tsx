'use client';

import { useState } from 'react';
import { resolveContentEn, resolvePromptView, type PromptSection } from '@/lib/drama';

/* ============================================================
   分镜卡的双语 prompt 展示（阶段 1 · 方案 A）
   - 卡面：只露 2 行中文描述（CSS line-clamp），不平铺全文
   - 展开面板：按三段分块，每段带标签与字数
       英文风格锁（style_lock，项目级唯一）
       中文内容（content，附英译对照参考）
       负向词（negative）
   - 底部「预览实际发送的混合版」开关：只读、默认折叠、显示拼接顺序
   - 不做中英切换（藏掉一半无法核对）
   阶段 1 后端可能尚未返回三段字段：全部按可空处理，显示「未提供」占位，
   不编造字段、不做任何推断补写。
   ============================================================ */

export function PromptSummary({ text }: { text: string | null }) {
  // 卡面摘要：最多两行
  if (!text) return <div className="text-[11px] text-ink-500">（未提供中文内容）</div>;
  return (
    <div className="text-[11.5px] text-ink-600 leading-5 line-clamp-2 break-words"
      title={text}>{text}</div>
  );
}

function SectionBlock({ s, enRef }: { s: PromptSection; enRef?: string | null }) {
  const isEn = s.lang === 'en';
  return (
    <div className="surface !p-3 space-y-1.5" style={{ borderRadius: 'var(--radius-sm)' }}>
      <div className="flex items-center gap-1.5 flex-wrap">
        <span className="text-[11.5px] font-medium text-white">{s.label}</span>
        <span className="chip-soft chip !py-0.5 !px-1.5 text-[9.5px]">{isEn ? '英文' : '中文'}</span>
        {isEn && s.text && (
          <span className="chip !py-0.5 !px-1.5 text-[9.5px]"
            style={{ background: 'rgba(var(--status-info-bg),0.12)', color: 'rgb(var(--status-info-fg))' }}
            title="英文段由中文内容生成；改中文后需重新生成才会同步">由中文生成</span>
        )}
        <span className="text-[10.5px] text-ink-500 tabular-nums ml-auto">{s.chars} 字</span>
      </div>
      {s.text ? (
        <div className="text-[11.5px] text-ink-700 leading-6 whitespace-pre-wrap break-words">{s.text}</div>
      ) : (
        <div className="text-[11px] text-ink-500">（未提供）</div>
      )}
      {!isEn && enRef && (
        <div className="pt-1.5" style={{ borderTop: '1px solid rgba(var(--ink-300),0.5)' }}>
          <div className="text-[10.5px] text-ink-500 mb-0.5">英译对照参考</div>
          <div className="text-[11px] text-ink-600 leading-5 whitespace-pre-wrap break-words">{enRef}</div>
        </div>
      )}
    </div>
  );
}

export default function DramaPromptPanel({ shot }: { shot: Record<string, any> }) {
  const view = resolvePromptView(shot);
  const contentEn = resolveContentEn(shot);
  const [showMixed, setShowMixed] = useState(false);

  return (
    <div className="space-y-2.5">
      {view.sections.map(s => (
        <SectionBlock key={s.key} s={s} enRef={s.key === 'content' ? contentEn : null} />
      ))}

      {view.enGeneratedFromZh && (
        <div className="text-[10.5px] text-ink-500 leading-5">
          英文段由中文内容生成；修改中文后需重新生成，英文段才会同步。
        </div>
      )}

      {/* 只读、默认折叠：预览实际发送的混合版拼接顺序 */}
      <div>
        <button type="button" className="btn-ghost !py-1 !px-2 text-[11px]"
          onClick={() => setShowMixed(v => !v)} aria-expanded={showMixed}>
          {showMixed ? '收起混合版预览' : '预览实际发送的混合版'}
        </button>
        {showMixed && (
          <div className="mt-1.5 surface !p-3 space-y-1.5" style={{ borderRadius: 'var(--radius-sm)' }}>
            <div className="text-[10.5px] text-ink-500">拼接顺序（只读）</div>
            <ol className="space-y-1">
              {view.sections.map((s, i) => (
                <li key={s.key} className="text-[11px] text-ink-600">
                  <span className="text-ink-500 tabular-nums mr-1">{i + 1}.</span>
                  <span className="text-ink-700">{s.label}</span>
                  <span className="text-ink-500 ml-1.5 tabular-nums">（{s.chars} 字{s.text ? '' : ' · 未提供'}）</span>
                </li>
              ))}
            </ol>
            {view.hasAny ? (
              <pre className="mt-1.5 text-[10.5px] text-ink-600 whitespace-pre-wrap break-words font-mono leading-5 max-h-40 overflow-y-auto">
                {view.sections.filter(s => s.text).map(s => s.text).join('\n\n')}
              </pre>
            ) : (
              <div className="text-[11px] text-ink-500">当前没有可发送的 prompt 段</div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
