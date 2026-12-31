// SPDX-FileCopyrightText: 2026 Rahul R
// SPDX-License-Identifier: Apache-2.0

import { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import { apiGet, type Me, type Role, can } from "./api";

export interface AuthState {
  me: Me | null;
  logout: () => void;
}

export const AuthContext = createContext<AuthState>({ me: null, logout: () => {} });

export function useAuth(): AuthState {
  return useContext(AuthContext);
}

export function useCan(need: Role): boolean {
  return can(useAuth().me?.role, need);
}

export interface ApiState<T> {
  data: T | null;
  error: string | null;
  loading: boolean;
  reload: () => void;
}

/**
 * GET `path` (null = don't fetch). When `pollMs` returns a number, refetch on that interval
 * (used for live run progress); return null to stop polling.
 */
export function useApi<T>(path: string | null, pollMs?: (data: T | null) => number | null): ApiState<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState<boolean>(path !== null);
  const [tick, setTick] = useState(0);
  const pollRef = useRef(pollMs);
  pollRef.current = pollMs;

  const reload = useCallback(() => setTick((t) => t + 1), []);

  useEffect(() => {
    if (path === null) {
      setLoading(false);
      return;
    }
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    setLoading((prev) => (data === null ? true : prev));
    apiGet<T>(path)
      .then((d) => {
        if (cancelled) return;
        setData(d);
        setError(null);
        const next = pollRef.current?.(d);
        if (next) timer = setTimeout(() => setTick((t) => t + 1), next);
      })
      .catch((e: unknown) => {
        if (cancelled) return;
        setError(e instanceof Error ? e.message : String(e));
        // A live view keeps trying (e.g. the server restarted) instead of freezing on one failed poll.
        if (pollRef.current) timer = setTimeout(() => setTick((t) => t + 1), 5000);
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [path, tick]);

  return { data, error, loading, reload };
}

export type ActionResult<R> = { ok: true; value: R } | { ok: false; error: string };

/** Run an async action, tracking busy/error state for buttons and forms. */
export function useAction() {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const run = useCallback(async <R,>(fn: () => Promise<R>): Promise<ActionResult<R>> => {
    setBusy(true);
    setError(null);
    try {
      const value = await fn();
      return { ok: true, value };
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      setError(msg);
      return { ok: false, error: msg };
    } finally {
      setBusy(false);
    }
  }, []);
  return { busy, error, setError, run };
}

/** Window event fired after settings change (e.g. the kill switch), so other views refresh right away. */
export const SETTINGS_CHANGED = "axl:settings-changed";

export function notifySettingsChanged(): void {
  window.dispatchEvent(new Event(SETTINGS_CHANGED));
}

export function useDocumentTitle(title: string): void {
  useEffect(() => {
    document.title = title ? `${title} · AX Launchpad` : "AX Launchpad";
  }, [title]);
}
