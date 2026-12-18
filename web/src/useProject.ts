import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api";
import { useAsync } from "./hooks";
import type { LedgerEvent, Report, RunRecord, Snapshot } from "./types";

const REFRESH_ACTIONS = new Set([
  "accepted", "qualification_recorded", "project_completed", "project_exhausted",
  "project_blocked", "project_paused", "project_stopped", "failed", "unknown_outcome",
  "assignment_scheduled", "source_recorded", "thread_created", "turn_start_fenced",
  "turn_running", "project_ready",
]);

export function useProject(projectId: string) {
  const snapshot = useAsync<Snapshot>(() => api.project(projectId), [projectId]);
  const report = useAsync<Report>(() => api.report(projectId), [projectId]);
  const [events, setEvents] = useState<LedgerEvent[]>([]);
  const [run, setRun] = useState<RunRecord | null>(null);
  const [cursor, setCursor] = useState(0);
  const [stream, setStream] = useState<"connecting" | "live" | "reconnecting" | "closed">("connecting");
  const cursorRef = useRef(0);
  const seen = useRef(new Set<number>());
  const refreshTimer = useRef<number | null>(null);

  useEffect(() => {
    setEvents([]);
    setRun(null);
    setCursor(0);
    cursorRef.current = 0;
    seen.current.clear();
  }, [projectId]);

  const scheduleRefresh = useCallback(() => {
    if (refreshTimer.current) window.clearTimeout(refreshTimer.current);
    refreshTimer.current = window.setTimeout(() => {
      void report.reload();
      void snapshot.reload();
    }, 1200);
  }, [report.reload, snapshot.reload]);

  useEffect(() => {
    if (!snapshot.data) return;
    setRun(snapshot.data.run);
    setEvents((current) => {
      const merged = [...snapshot.data!.events, ...current];
      const unique = new Map<number, LedgerEvent>();
      for (const event of merged) unique.set(event.seq, event);
      return Array.from(unique.values()).sort((a, b) => a.seq - b.seq).slice(-500);
    });
    for (const event of snapshot.data.events) seen.current.add(event.seq);
    cursorRef.current = Math.max(cursorRef.current, snapshot.data.cursor);
    setCursor(cursorRef.current);
  }, [snapshot.data]);

  useEffect(() => {
    const source = new EventSource(api.streamUrl(projectId, cursorRef.current));
    setStream("connecting");
    source.addEventListener("open", () => setStream("live"));
    source.addEventListener("snapshot", (message) => {
      try {
        const payload = JSON.parse((message as MessageEvent).data) as { run: RunRecord | null; cursor: number };
        if (payload.run) setRun(payload.run);
        if (payload.cursor > cursorRef.current) {
          cursorRef.current = payload.cursor;
          setCursor(payload.cursor);
        }
        setStream("live");
      } catch {
        setStream("reconnecting");
      }
    });
    source.addEventListener("ledger", (message) => {
      try {
        const event = JSON.parse((message as MessageEvent).data) as LedgerEvent;
        if (seen.current.has(event.seq)) return;
        seen.current.add(event.seq);
        setEvents((current) => [...current, event].sort((a, b) => a.seq - b.seq).slice(-500));
        cursorRef.current = Math.max(cursorRef.current, event.seq);
        setCursor(cursorRef.current);
        if (REFRESH_ACTIONS.has(event.action)) scheduleRefresh();
      } catch {
        setStream("reconnecting");
      }
    });
    source.addEventListener("run", (message) => {
      try {
        const payload = JSON.parse((message as MessageEvent).data) as { run: RunRecord | null };
        setRun(payload.run);
        if (payload.run && ["completed", "blocked", "failed", "stopped", "paused", "exhausted",
          "needs_reconciliation", "awaiting_connection"].includes(payload.run.state)) {
          scheduleRefresh();
        }
      } catch {
        setStream("reconnecting");
      }
    });
    source.addEventListener("error", () => {
      setStream(source.readyState === EventSource.CLOSED ? "closed" : "reconnecting");
    });
    return () => {
      source.close();
      if (refreshTimer.current) window.clearTimeout(refreshTimer.current);
    };
  }, [projectId, scheduleRefresh]);

  useEffect(() => {
    const active = run && ["launching", "running", "pausing", "stopping"].includes(run.state);
    if (!active) return;
    const timer = window.setInterval(() => {
      void snapshot.reload();
      void report.reload();
    }, 5000);
    return () => window.clearInterval(timer);
  }, [run?.state, snapshot.reload, report.reload]);

  const refreshAll = useCallback(async () => {
    await Promise.all([snapshot.reload(), report.reload()]);
  }, [snapshot.reload, report.reload]);

  return { snapshot, report, events, run, cursor, stream, refreshAll };
}
