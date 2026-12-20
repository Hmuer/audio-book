'use client';

// W408：小说任务 names 状态的共享读取缓存。
// 作品列表标题 / 任务页页头 / 立意页 / 设定·角色·大纲预览 / 起名标签都读同一份 names；
// 同一 jobId 只发一次请求，起名标签 mutation 后 refresh 会通知所有订阅者。
import { useCallback, useEffect, useState } from 'react';
import { api } from './api';
import { novelNameErrorText, normalizeNovelNamesResp, type NovelNamesResp } from './novelNames';

interface NovelNamesEntry {
  data: NovelNamesResp | null;
  loading: boolean;
  error: string;
  /** candidates 参数（0=只读展示；5=起名标签） */
  candidates: number;
}

const EMPTY: NovelNamesEntry = { data: null, loading: false, error: '', candidates: 0 };
const cache = new Map<string, NovelNamesEntry>();
const subscribers = new Map<string, Set<(s: NovelNamesEntry) => void>>();
const inflight = new Map<string, Promise<NovelNamesEntry>>();

function publish(id: string, entry: NovelNamesEntry): NovelNamesEntry {
  const prev = cache.get(id);
  let next = entry;
  if (prev?.data && entry.data && prev.candidates > entry.candidates) {
    next = { ...prev, loading: false, error: entry.error };
  }
  cache.set(id, next);
  const set = subscribers.get(id);
  if (set) for (const fn of set) fn(next);
  return next;
}

async function fetchNovelNames(id: string, candidates: number, force = false): Promise<NovelNamesEntry> {
  const cur = cache.get(id);
  if (!force && cur?.data && cur.candidates >= candidates && !cur.error) return cur;
  const key = `${id}:${candidates}`;
  const running = inflight.get(key);
  if (running && !force) return running;
  const prev = cache.get(id) || EMPTY;
  publish(id, { ...prev, loading: true, error: '' });
  const p = (async () => {
    try {
      const raw = await api.novelNames(id, candidates);
      const data = normalizeNovelNamesResp({ ...(raw as any), novel_job_id: (raw as any)?.novel_job_id || id });
      return publish(id, { data, loading: false, error: '', candidates });
    } catch (e: any) {
      const p2 = cache.get(id) || EMPTY;
      return publish(id, { ...p2, loading: false, error: novelNameErrorText(e), candidates: p2.data ? p2.candidates : candidates });
    } finally {
      inflight.delete(key);
    }
  })();
  inflight.set(key, p);
  return p;
}

export interface UseNovelNamesResult {
  data: NovelNamesResp | null;
  loading: boolean;
  error: string;
  refresh: (opts?: { candidates?: number }) => Promise<NovelNamesEntry | null>;
}

export function useNovelNames(
  id: string | null | undefined,
  opts: { candidates?: number; enabled?: boolean } = {},
): UseNovelNamesResult {
  const key = id ? String(id) : '';
  const candidates = Number.isFinite(Number(opts.candidates)) ? Number(opts.candidates) : 0;
  const enabled = opts.enabled !== false;
  const [state, setState] = useState<NovelNamesEntry>(() => (key && cache.get(key) ? cache.get(key)! : EMPTY));

  useEffect(() => {
    if (!key || !enabled) return;
    let set = subscribers.get(key);
    if (!set) { set = new Set(); subscribers.set(key, set); }
    set.add(setState);
    setState(cache.get(key) || EMPTY);
    void fetchNovelNames(key, candidates);
    return () => { set!.delete(setState); };
  }, [key, enabled, candidates]);

  const refresh = useCallback(
    async (opts2?: { candidates?: number }) => {
      if (!key) return null;
      return fetchNovelNames(key, opts2?.candidates ?? candidates, true);
    },
    [key, candidates],
  );

  const effective = key ? (cache.get(key) || state) : EMPTY;
  return { data: effective.data, loading: effective.loading, error: effective.error, refresh };
}
