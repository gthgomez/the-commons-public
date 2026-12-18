import { createContext, useCallback, useContext, useMemo, useState, type ReactNode } from "react";
import { CheckCircle2, Info, OctagonAlert, X } from "lucide-react";

type ToastTone = "info" | "success" | "danger";
type Toast = { id: number; message: string; tone: ToastTone };

const ToastContext = createContext<{
  notify: (message: string, tone?: ToastTone) => void;
}>({ notify: () => undefined });

export function useToast() {
  return useContext(ToastContext);
}

export function ToastProvider({ children }: { children: ReactNode }) {
  const [toasts, setToasts] = useState<Toast[]>([]);

  const notify = useCallback((message: string, tone: ToastTone = "info") => {
    const id = Date.now() + Math.random();
    setToasts((current) => [...current.slice(-3), { id, message, tone }]);
    window.setTimeout(() => {
      setToasts((current) => current.filter((item) => item.id !== id));
    }, 6000);
  }, []);

  const value = useMemo(() => ({ notify }), [notify]);

  return (
    <ToastContext.Provider value={value}>
      {children}
      <div className="toast-region" role="status" aria-live="polite">
        {toasts.map((toast) => (
          <div key={toast.id} className={`toast toast--${toast.tone}`}>
            {toast.tone === "success" ? <CheckCircle2 size={17} aria-hidden="true" />
              : toast.tone === "danger" ? <OctagonAlert size={17} aria-hidden="true" />
                : <Info size={17} aria-hidden="true" />}
            <span>{toast.message}</span>
            <button
              type="button" className="icon-button" aria-label="Dismiss notification"
              onClick={() => setToasts((current) => current.filter((item) => item.id !== toast.id))}
            >
              <X size={15} aria-hidden="true" />
            </button>
          </div>
        ))}
      </div>
    </ToastContext.Provider>
  );
}
