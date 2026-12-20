'use client';

// W405：漫剧项目 names 状态的共享读取缓存。
// 项目页头 / 右侧项目信息 / 全局总纲原位块 / 作品库列表 / 起名标签都读同一份 names；
// 同一剧集只发一次请求，起名标签 mutation 后 refresh 会通知所有订阅者更新展示。
import { useCallback, useEffect, useState } from 'react';
import { api } from './api';
import { dramaNameErrorText, normalizeDramaNamesResp, type DramaNamesResp } from './dramaNames';

interface NamesEntry {
  data: DramaNamesResp | null;
  loading: boolean;
  error: string;
  /** 该份数据请求的 candidates 参数（0=只读展示；5=起名标签） */
  candidates: number;
}

const EMPTY: NamesEntry = { data: null, loading: false, error: '', candidates: 0 };
const cache = new Map<string, NamesEntry>();
const subscribers = new Map<string, Set<(s: NamesEntry) => void>>();
const inflight = new Map<string, Promise<NamesEntry>>();

function publish(id: string, entry: NamesEntry): NamesEntry {
  const prev = cache.get(id);
  // 不用更"瘦"的数据覆盖已有带候选的数据
  let next = entry;
  if (prev?.data && entry.data && prev.candidates > entry.candidates) {
    next = { ...prev, loading: false, error: entry.error };
  }
  cache.set(id, next);
  const set = subscribers.get(id);
  if (set) for (const fn of set) fn(next);
  return next;
}

async function fetchDramaNames(id: string, candidates: number, force = false): Promise<NamesEntry> {
  const cur = cache.get(id);
  if (!force && cur?.data && cur.candidates >= candidates && !cur.error) return cur;
  const key = `${id}:${candidates}`;
  const running = inflight.get(key);
  if (running && !force) return running;
  const prev = cache.get(id) || EMPTY;
  publish(id, { ...prev, loading: true, error: '' });
  const p = (async () => {
    try {
      const raw = await api.dramaNames(id, candidates);
      const data = normalizeDramaNamesResp({ ...(raw as any), drama_id: (raw as any)?.drama_id || id });
      return publish(id, { data, loading: false, error: '', candidates });
    } catch (e: any) {
      const p2 = cache.get(id) || EMPTY;
      // 保留旧数据（可继续用旧名字渲染）；错误交给调用方展示
      return publish(id, { ...p2, loading: false, error: dramaNameErrorText(e), candidates: p2.data ? p2.candidates : candidates });
    } finally {
      inflight.delete(key);
    }
  })();
  inflight.set(key, p);
  return p;
}

export interface UseDramaNamesResult {
  data: DramaNamesResp | null;
  loading: boolean;
  error: string;
  refresh: (opts?: { candidates?: number }) => Promise<NamesEntry | null>;
}

/**
 * 读项目起名状态；id 为空或 enabled=false 时不请求。
 * candidates=0 只读展示（不触发生成候选）；起名标签用 candidates=5。
 */
export function useDramaNames(
  id: string | null | undefined,
  opts: { candidates?: number; enabled?: boolean } = {},
): UseDramaNamesResult {
  const key = id ? String(id) : '';
  const candidates = Number.isFinite(Number(opts.candidates)) ? Number(opts.candidates) : 0;
  const enabled = opts.enabled !== false;
  const [state, setState] = useState<NamesEntry>(() => (key && cache.get(key) ? cache.get(key)! : EMPTY));

  useEffect(() => {
    if (!key || !enabled) return;
    let set = subscribers.get(key);
    if (!set) { set = new Set(); subscribers.set(key, set); }
    set.add(setState);
    setState(cache.get(key) || EMPTY);
    void fetchDramaNames(key, candidates);
    return () => { set!.delete(setState); };
  }, [key, enabled, candidates]);

  const refresh = useCallback(
    async (opts2?: { candidates?: number }) => {
      if (!key) return null;
      return fetchDramaNames(key, opts2?.candidates ?? candidates, true);
    },
    [key, candidates],
  );

  const effective = key ? (cache.get(key) || state) : EMPTY;
  return { data: effective.data, loading: effective.loading, error: effective.error, refresh };
}

/** 清空共享缓存（仅测试/退出登录场景用；正常页面刷新不需要） */
export function clearDramaNamesCache(): void {
  cache.clear();
  inflight.clear();
}
