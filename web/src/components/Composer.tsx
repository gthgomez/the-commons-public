import { useEffect, useRef, useState } from "react";
import { ArrowUp, CornerDownLeft } from "lucide-react";
import { classNames } from "../format";

export function Composer({
  value, onChange, onSubmit, busy = false, placeholder, submitLabel = "Review plan",
  storageKey, autoFocus = false, compact = false, hint,
}: {
  value: string;
  onChange: (value: string) => void;
  onSubmit: () => void;
  busy?: boolean;
  placeholder?: string;
  submitLabel?: string;
  storageKey?: string;
  autoFocus?: boolean;
  compact?: boolean;
  hint?: string;
}) {
  const ref = useRef<HTMLTextAreaElement>(null);
  const [restored, setRestored] = useState(false);

  useEffect(() => {
    if (!storageKey) return;
    // Never restore persistent text left behind by previous clients.
    window.localStorage.removeItem(storageKey);
    const stored = window.sessionStorage.getItem(storageKey);
    if (stored && !value.trim()) {
      window.sessionStorage.removeItem(storageKey);
      onChange(stored);
      setRestored(true);
    }
    // Restore once on mount.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (storageKey && window.sessionStorage.getItem(storageKey) !== value)
      window.sessionStorage.removeItem(storageKey);
  }, [value, storageKey]);

  useEffect(() => {
    if (!ref.current) return;
    ref.current.style.height = "auto";
    ref.current.style.height = `${Math.min(ref.current.scrollHeight, compact ? 220 : 340)}px`;
  }, [value, compact]);

  const submit = () => {
    if (!value.trim() || busy) return;
    onSubmit();
  };

  return (
    <div className={classNames("composer", compact && "composer--compact")}>
      <label className="sr-only" htmlFor="composer-input">
        {compact ? "Ask a follow-up question" : "Research question"}
      </label>
      <textarea
        id="composer-input"
        ref={ref}
        readOnly={busy}
        value={value}
        rows={compact ? 2 : 3}
        maxLength={4000}
        autoFocus={autoFocus}
        onChange={(event) => {
          setRestored(false);
          onChange(event.target.value);
        }}
        onKeyDown={(event) => {
          if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
            event.preventDefault();
            submit();
          }
        }}
        placeholder={placeholder || "What do you want to understand?"}
      />
      <div className="composer__foot">
        <div className="composer__hint">
          {restored ? <span className="composer__restored">Draft restored</span> : null}
          {hint ? <span>{hint}</span> : null}
          <span className="composer__shortcut"><CornerDownLeft size={13} aria-hidden="true" /> Ctrl + Enter</span>
        </div>
        <button
          type="button"
          className="composer__submit"
          onClick={submit}
          disabled={!value.trim() || busy}
          aria-label={busy ? "Saving" : submitLabel}
        >
          {busy ? <span className="spinner" aria-hidden="true" /> : <>{!compact && submitLabel} <ArrowUp size={19} aria-hidden="true" /></>}
        </button>
      </div>
      <span className="sr-only">{value.length}/4000 characters</span>
    </div>
  );
}
