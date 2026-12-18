import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiError } from "./api";

export function useAsync<T>(loader: () => Promise<T>, deps: unknown[] = []) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<ApiError | Error | null>(null);
  const [loading, setLoading] = useState(true);
  const generation = useRef(0);

  const reload = useCallback(async () => {
    const current = ++generation.current;
    setLoading(true);
    setError(null);
    try {
      const value = await loader();
      if (current === generation.current) setData(value);
    } catch (caught) {
      if (current === generation.current) setError(caught as Error);
    } finally {
      if (current === generation.current) setLoading(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);

  useEffect(() => {
    void reload();
    return () => {
      generation.current += 1;
    };
  }, [reload]);

  return { data, error, loading, reload, setData };
}

export function useDebouncedValue<T>(value: T, delay = 400) {
  const [debounced, setDebounced] = useState(value);
  useEffect(() => {
    const timer = window.setTimeout(() => setDebounced(value), delay);
    return () => window.clearTimeout(timer);
  }, [value, delay]);
  return debounced;
}

export function useOnline() {
  const [online, setOnline] = useState(typeof navigator === "undefined" ? true : navigator.onLine);
  useEffect(() => {
    const on = () => setOnline(true);
    const off = () => setOnline(false);
    window.addEventListener("online", on);
    window.addEventListener("offline", off);
    return () => {
      window.removeEventListener("online", on);
      window.removeEventListener("offline", off);
    };
  }, []);
  return online;
}

export function useDocumentTitle(title: string) {
  useEffect(() => {
    document.title = title ? `${title} · The Commons` : "The Commons";
  }, [title]);
}

export function useDebouncedCallback<A extends unknown[]>(callback: (...args: A) => void, delay = 600) {
  const timer = useRef<number | null>(null);
  const latest = useRef(callback);
  latest.current = callback;
  const cancel = useCallback(() => {
    if (timer.current) {
      window.clearTimeout(timer.current);
      timer.current = null;
    }
  }, []);
  useEffect(() => cancel, [cancel]);
  const debounced = useCallback((...args: A) => {
    if (timer.current) window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => latest.current(...args), delay);
  }, [delay]);
  return useMemo(() => Object.assign(debounced, { cancel }), [debounced, cancel]);
}
