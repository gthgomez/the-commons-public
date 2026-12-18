import type { ButtonHTMLAttributes, ReactNode, Ref } from "react";
import {
  AlertTriangle, BadgeCheck, CheckCircle2, Circle, CircleDashed, CircleHelp, Compass,
  Loader2, OctagonAlert, XCircle,
} from "lucide-react";
import { classNames } from "../format";

export function CommonsMark({ size = 28 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 32 32" aria-hidden="true" className="commons-mark">
      <circle cx="16" cy="16" r="14" fill="none" stroke="currentColor" strokeWidth="1.6" />
      <circle cx="11.5" cy="13" r="3.2" fill="currentColor" opacity="0.9" />
      <circle cx="20.5" cy="13" r="3.2" fill="currentColor" opacity="0.55" />
      <circle cx="16" cy="21" r="3.2" fill="currentColor" opacity="0.75" />
      <path d="M14 15.6 18 15.6M13 16.5 15 19M19 16.5 17 19" stroke="currentColor" strokeWidth="1.2" />
    </svg>
  );
}

export function Button({
  children, variant = "primary", size = "md", busy = false, className, ...props
}: ButtonHTMLAttributes<HTMLButtonElement> & {
  variant?: "primary" | "secondary" | "quiet" | "danger";
  size?: "sm" | "md";
  busy?: boolean;
  ref?: Ref<HTMLButtonElement>;
}) {
  return (
    <button
      {...props}
      disabled={props.disabled || busy}
      className={classNames("button", `button--${variant}`, `button--${size}`, className)}
    >
      {busy ? <Loader2 size={16} className="spin" aria-hidden="true" /> : null}
      {children}
    </button>
  );
}

export function StateBadge({ state, demo = false }: { state?: string; demo?: boolean }) {
  if (demo) {
    return <span className="badge badge--demo"><Circle size={13} aria-hidden="true" /> Sample</span>;
  }
  const map: Record<string, { label: string; tone: string; icon: ReactNode }> = {
    ready: { label: "Ready", tone: "neutral", icon: <Circle size={13} aria-hidden="true" /> },
    running: { label: "Running", tone: "accent", icon: <Loader2 size={13} className="spin" aria-hidden="true" /> },
    pausing: { label: "Pausing", tone: "caution", icon: <Loader2 size={13} className="spin" aria-hidden="true" /> },
    paused: { label: "Paused", tone: "caution", icon: <CircleDashed size={13} aria-hidden="true" /> },
    stopping: { label: "Stopping", tone: "caution", icon: <Loader2 size={13} className="spin" aria-hidden="true" /> },
    stopped: { label: "Stopped", tone: "neutral", icon: <Circle size={13} aria-hidden="true" /> },
    completed: { label: "Completed", tone: "supported", icon: <CheckCircle2 size={13} aria-hidden="true" /> },
    exhausted: { label: "Limit reached", tone: "caution", icon: <AlertTriangle size={13} aria-hidden="true" /> },
    blocked: { label: "Needs attention", tone: "danger", icon: <OctagonAlert size={13} aria-hidden="true" /> },
    failed: { label: "Failed", tone: "danger", icon: <XCircle size={13} aria-hidden="true" /> },
    interrupted: { label: "Interrupted", tone: "caution", icon: <AlertTriangle size={13} aria-hidden="true" /> },
    needs_reconciliation: { label: "Needs reconciliation", tone: "caution", icon: <AlertTriangle size={13} aria-hidden="true" /> },
    awaiting_connection: { label: "Provider unavailable", tone: "danger", icon: <XCircle size={13} aria-hidden="true" /> },
    unavailable: { label: "Unavailable", tone: "danger", icon: <XCircle size={13} aria-hidden="true" /> },
  };
  const item = map[state || ""] || { label: state || "Unknown", tone: "neutral", icon: <Circle size={13} /> };
  return <span className={`badge badge--${item.tone}`}>{item.icon}{item.label}</span>;
}

export function EvidenceBadge({ disposition, label }: { disposition?: string; label?: string }) {
  const map: Record<string, { text: string; tone: string; icon: ReactNode }> = {
    supported: { text: "Supported", tone: "supported", icon: <CheckCircle2 size={14} aria-hidden="true" /> },
    qualified: { text: "Qualified", tone: "supported", icon: <BadgeCheck size={14} aria-hidden="true" /> },
    contradicted: { text: "Contradicted", tone: "danger", icon: <XCircle size={14} aria-hidden="true" /> },
    "insufficient-evidence": { text: "Insufficient evidence", tone: "caution", icon: <AlertTriangle size={14} aria-hidden="true" /> },
    unresolved: { text: "Unresolved", tone: "unknown", icon: <CircleHelp size={14} aria-hidden="true" /> },
    unqualified: { text: "Unverified", tone: "unknown", icon: <CircleDashed size={14} aria-hidden="true" /> },
    exploratory: { text: "Exploratory", tone: "unknown", icon: <Compass size={14} aria-hidden="true" /> },
    blocked: { text: "Blocked", tone: "danger", icon: <OctagonAlert size={14} aria-hidden="true" /> },
    reproduced: { text: "Reproduced", tone: "reproduced", icon: <BadgeCheck size={14} aria-hidden="true" /> },
  };
  const item = map[disposition || ""] || { text: label || disposition || "Unverified", tone: "unknown", icon: <Circle size={14} aria-hidden="true" /> };
  return <span className={`badge badge--${item.tone}`}>{item.icon}{label || item.text}</span>;
}

export function Callout({
  tone = "info", title, children, action,
}: { tone?: "info" | "caution" | "danger" | "success"; title: string; children?: ReactNode; action?: ReactNode }) {
  return (
    <div className={`callout callout--${tone}`} role={tone === "danger" ? "alert" : undefined}>
      <div className="callout__body">
        <strong>{title}</strong>
        {children ? <div className="callout__text">{children}</div> : null}
      </div>
      {action ? <div className="callout__action">{action}</div> : null}
    </div>
  );
}

export function Skeleton({ lines = 3 }: { lines?: number }) {
  return (
    <div className="skeleton" aria-hidden="true">
      {Array.from({ length: lines }).map((_, index) => (
        <div className="skeleton__line" key={index} style={{ width: `${88 - index * 9}%` }} />
      ))}
    </div>
  );
}

export function EmptyState({ title, children, action }: { title: string; children?: ReactNode; action?: ReactNode }) {
  return (
    <div className="empty-state">
      <CommonsMark size={34} />
      <h3>{title}</h3>
      {children ? <p>{children}</p> : null}
      {action}
    </div>
  );
}

export function Spinner({ label = "Loading" }: { label?: string }) {
  return <span className="inline-loading"><Loader2 size={16} className="spin" aria-hidden="true" /> {label}</span>;
}
