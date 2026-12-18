import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { api, ApiError } from "./api";
import { useOnline } from "./hooks";
import type { ProviderStatus, Status } from "./types";

interface WorkspaceValue {
  status: Status | null;
  provider: ProviderStatus | null;
  online: boolean;
  loading: boolean;
  error: Error | null;
  refresh: () => Promise<void>;
  setStatus: (status: Status) => void;
}

const WorkspaceContext = createContext<WorkspaceValue>({
  status: null, provider: null, online: true, loading: true, error: null,
  refresh: async () => undefined, setStatus: () => undefined,
});

export function useWorkspace() {
  return useContext(WorkspaceContext);
}

export function WorkspaceProvider({ children }: { children: ReactNode }) {
  const [status, setStatus] = useState<Status | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<Error | null>(null);
  const online = useOnline();

  const refresh = useCallback(async () => {
    try {
      const value = await api.status();
      setStatus(value);
      setError(null);
    } catch (caught) {
      setError(caught as Error);
      if (caught instanceof ApiError && caught.status === 401) {
        window.dispatchEvent(new CustomEvent("commons:auth-expired"));
      }
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const value = useMemo<WorkspaceValue>(() => ({
    status, provider: status?.provider || null, online, loading, error, refresh, setStatus,
  }), [status, online, loading, error, refresh]);

  return <WorkspaceContext.Provider value={value}>{children}</WorkspaceContext.Provider>;
}
