import { useState, type FormEvent } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { ArrowRight, History } from "lucide-react";
import { Button, Callout, Skeleton } from "../../components/ui";
import { relativeTime } from "../../format";
import { useAsync, useDocumentTitle } from "../../hooks";
import { records, type Journal, type Spec } from "./model";
import { RecoveryJournal } from "./Journal";
import "./recovery.css";

function Create({ spec }: { spec: Spec }) {
  const navigate = useNavigate();
  const [busy, setBusy] = useState("");
  const [error, setError] = useState({ source: "", message: "" });
  const [raw, setRaw] = useState(() => JSON.stringify(spec, null, 2));
  const [head, setHead] = useState("");
  const [file, setFile] = useState<File>();

  async function open(source: string, action: () => Promise<Journal>) {
    if (busy) return;
    setBusy(source);
    setError({ source: "", message: "" });
    try {
      const journal = await action();
      navigate("/library/recovery/" + journal.id);
    } catch (e) {
      setError({ source, message: e instanceof Error ? e.message : "Could not open the investigation." });
    } finally {
      setBusy("");
    }
  }

  function restore(event: FormEvent) {
    event.preventDefault();
    void open("restore", async () => {
      if (!file || file.size > 786432) throw new Error("Choose a journal up to 768 KiB.");
      const contents = new TextDecoder("utf-8", { fatal: true }).decode(await file.arrayBuffer());
      return records.restore(contents, head.trim());
    });
  }

  const problem = (source: string) => error.source === source
    ? <p id={source+"-error"} role="alert" className="field-error">{error.message}</p> : null;

  return (
    <section className="recovery-new" aria-labelledby="example-title">
      <p className="eyebrow">Worked example · simulated data</p>
      <h2 id="example-title">{spec.objective}</h2>
      <p>Start with nine parts low noise to one part high outliers. Choose one estimator, check its
        results, then reverse the weights to see which earlier choices deserve another look.</p>
      <div className="recovery-actions">
        <Button disabled={!!busy} busy={busy === "example"}
          onClick={() => void open("example", () => records.start(JSON.stringify(spec)))}>
          Start example <ArrowRight size={16} aria-hidden="true" />
        </Button>
        <span className="recovery-note">2 measurements · 2 independent calculations</span>
      </div>
      {problem("example")}
      <details>
        <summary>Supply my own evidence</summary>
        <p>Compare two to eight methods across two conditions. Use integer rewards, with larger values
          preferred. Give each method two preliminary scores and equal-sized sets of observations
          for validation. Each measurement reserves one check. Mark unavailable methods as unauthorized.</p>
        <form onSubmit={(event) => { event.preventDefault(); void open("custom", () => records.start(raw)); }}>
          <label className="field">Evidence JSON
            <textarea className="mono" rows={14} value={raw} onChange={e => setRaw(e.target.value)}
              spellCheck={false} required aria-describedby={error.source === "custom" ? "custom-error" : undefined} />
          </label>
          {problem("custom")}
          <Button disabled={!!busy} busy={busy === "custom"}>Start investigation</Button>
        </form>
      </details>
      <details>
        <summary>Restore private journal</summary>
        <form onSubmit={restore}>
          <p>Use your own export and its separately saved digest. Restoring a matching copy keeps the
            recorded allowance. A different local version will block the restore.</p>
          <label className="field">Journal file
            <input type="file" required accept=".json,application/json"
              onChange={e => setFile(e.target.files?.[0])} />
          </label>
          <label className="field">Saved digest
            <input required minLength={64} maxLength={64} className="mono" value={head}
              aria-describedby={error.source === "restore" ? "restore-error" : undefined}
              onChange={e => setHead(e.target.value)} />
          </label>
          {problem("restore")}
          <Button disabled={!!busy} busy={busy === "restore"}>Restore journal</Button>
        </form>
      </details>
    </section>
  );
}

export default function Recovery() {
  const { id } = useParams();
  return id ? <RecoveryJournal /> : <RecoveryIndex />;
}

function RecoveryIndex() {
  useDocumentTitle("Decision recovery");
  const list = useAsync(records.list);
  const example = useAsync(records.example);
  return (
    <div className="page recovery">
      <Link to="/library">Library</Link>
      <header className="page-head">
        <div>
          <p className="eyebrow">Experimental · local calculations only</p>
          <h1>Decision recovery</h1>
          <p className="page-head__lede">Correct evidence, preserve valid measurements and revisit
            an alternative that lost its research slot. This workspace sends no model requests.</p>
        </div>
      </header>
      <div className="recovery-grid">
        <div>
          {example.error && <Callout tone="danger" title="Could not open the example"
            action={<Button onClick={example.reload}>Retry</Button>}>{example.error.message}</Callout>}
          {example.data ? <Create spec={example.data} /> : example.loading && <Skeleton />}
        </div>
        <section aria-labelledby="recents-title">
          <h2 id="recents-title">Continue an investigation</h2>
          {list.loading && <Skeleton />}
          {list.error && <Callout tone="danger" title="Could not open the library"
            action={<Button onClick={list.reload}>Retry</Button>}>{list.error.message}</Callout>}
          {list.data?.length === 0 &&
            <p className="recovery-note"><History size={16} aria-hidden="true" /> No local journals yet.
              Start the example or bring your own observations.</p>}
          <ul className="recovery-list">
            {list.data?.map(item => <li key={item.id}>{item.error
              ? <Callout tone="caution" title={item.error}>{item.id}</Callout>
              : <Link to={item.id}>{item.objective}<span className="recovery-note">
                {item.paused ? "Paused · " : ""}Revision {item.revision} · {relativeTime(item.updated)}
              </span></Link>}</li>)}
          </ul>
        </section>
      </div>
    </div>
  );
}
