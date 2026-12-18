import { useEffect, useRef, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { ArrowLeft, Download, RefreshCw } from "lucide-react";
import { Button, Callout, Skeleton } from "../../components/ui";
import { useAsync, useDocumentTitle } from "../../hooks";
import { name, records, type Command, type Journal } from "./model";
import { Proposals, Workflow } from "./Workflow";

const status: Record<string, string> = {
  eligible: "Available", unapproved: "Outside scope", inactive: "Inactive", attempted: "Attempted",
  missing_support: "Missing support", unaffordable: "No allowance", paused: "Paused",
  blocked: "Blocked", unsettled: "Check pending", out_of_scope: "Outside scope",
};
const verbs: Record<string, string> = {
  start: "Started investigation", select: "Chose method", measure: "Measured samples",
  verify: "Verified sums", correct: "Audited weights", propose: "Sealed proposal",
  reveal: "Revealed proposals", pause: "Paused", resume: "Resumed", close: "Closed measurement",
  review: "Reviewed changes", dispute: "Disputed source", restrict: "Restricted source",
};

function Screen({ view }: { view: Journal }) {
  return <section>
    <h2>Screening evidence</h2>
    <p className="recovery-note">{view.source}</p>
    <p>The total multiplies each screening score by its weight and adds the results. Higher totals rank first.</p>
    <table className="recovery-table">
      <caption className="sr-only">Screen scores in the supplied order</caption>
      <thead><tr>
        <th scope="col">Method</th>
        {view.strata.map((condition, i) => <th scope="col" key={condition}>
          {condition}<span className="recovery-note">× {view.weights[i]}</span>
        </th>)}
        <th scope="col">Total</th>
      </tr></thead>
      <tbody>
        {view.methods.map(m => <tr key={m.id} className={m.id === view.recommended ? "recommended" : ""}>
          <th scope="row">{m.label}<span className="recovery-note">{m.id} · {!m.authorized
            ? "Outside scope" : m.disputed ? "Disputed" : m.id === view.recommended ? "Screen leader" : status[m.reason] ?? m.reason}</span></th>
          <td>{m.screen[0]}</td><td>{m.screen[1]}</td><td><strong>{m.score}</strong></td>
        </tr>)}
      </tbody>
    </table>
  </section>;
}

function Findings({ view }: { view: Journal }) {
  if (!view.verified.length && !view.suspended.length) return null;
  return <section>
    <h2>Verified measurements</h2>
    <p className="recovery-note">Ranked only among checked methods. A second implementation checked
      the same observations. Independent samples would be needed to test generalization.</p>
    {view.verified.map(item => <article key={item.method} className="recovery-finding">
      <div className="recovery-line">
        <h3>{name(view, item.method)}{view.leader === item.method && <span> · Measured leader</span>}</h3>
        <strong>{item.total}</strong>
      </div>
      <p>Stratum sums {item.sums.join(" / ")} · weights {view.weights.join(" / ")}</p>
      {item.measured_at !== view.revision && <p>Original total {item.measured_total} at
        revision {item.measured_at}. The original sums still hold.</p>}
      {item.agrees === false && <Callout title="Reported value rejected" tone="caution">
        The reported {item.reported} disagrees with the checked {item.measured_total}
        at revision {item.measured_at}.</Callout>}
      {item.agrees === true && <p>Reported total matched the original calculation.</p>}
      <p className="recovery-note">SQLite check · {item.receipt} · {item.anchor}</p>
    </article>)}
    {view.suspended.length > 0 && <Callout tone="caution" title="Suspended measurements">
      {view.suspended.map(k => name(view, k)).join(", ")}. Their evidence is disputed or unavailable.
    </Callout>}
  </section>;
}

function History({ view }: { view: Journal }) {
  return <section>
    <h2>Research history</h2>
    {view.decisions.map(d => <article key={d.id} className="recovery-decision">
      <h3>{name(view, d.selected)} · {d.weights.join(" / ")}</h3>
      <p>{d.reason}</p>
      <p className="recovery-note">{d.id} · {d.remaining.search} {d.remaining.search === 1 ? "measurement" : "measurements"} available at selection</p>
      {d.rank_sum && <p>Proposal leader · {name(view, d.rank_sum)}</p>}
      <p>Screen order at selection · {d.ranking.map(k => name(view, k)).join(" → ")}</p>
      {d.deferred.length > 0 && <p>Deferred for this measurement · {d.deferred.map(k => name(view, k)).join(", ")}</p>}
    </article>)}
    <details>
      <summary>Claim status and review record</summary>
      <p>Each claim refers to a particular source or set of weights. Suspended measurements stay
        outside the current ranking, even when the original calculation still holds.</p>
      <dl className="recovery-claims">
        {Object.entries(view.status).map(([key, state]) =>
          <div key={key}><dt>{key}</dt><dd>{state}</dd></div>)}
      </dl>
      {view.dispositions.map(event => <p key={event.subject + event.change}>
        <strong>{event.subject}</strong> · {event.disposition} · {event.reason}</p>)}
    </details>
    <details>
      <summary>Journal actions ({view.history.length})</summary>
      <ol className="recovery-list">
        {view.history.map(step => <li key={step.step}>
          <strong>{step.step}. {verbs[step.action]}</strong>
          {step.method && " · " + name(view, step.method)}
          {step.weights && " · " + step.weights.join(" / ")}
          {step.reason && <p>{step.reason}</p>}
          <time className="recovery-note" dateTime={step.captured}>
            {new Date(step.captured).toLocaleString()}
          </time>
        </li>)}
      </ol>
    </details>
  </section>;
}

function Export({ view }: { view: Journal }) {
  const [busy, setBusy] = useState(false);
  const [agreed, setAgreed] = useState(false);
  const [error, setError] = useState("");

  async function download() {
    setBusy(true);
    setError("");
    try {
      await records.download(view);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Cannot download this journal.");
    } finally {
      setBusy(false);
    }
  }

  return <details className="recovery-export">
    <summary>Export private journal</summary>
    <p>Save the digest separately. Restore checks every event against it. The journal
      contains original observations, suspended sources and all proposals, including sealed ones.
      Keep the file private.</p>
    <label className="field">Journal digest<input className="mono" readOnly value={view.head}
      onFocus={e => e.currentTarget.select()} /></label>
    <label className="recovery-confirm">
      <input type="checkbox" checked={agreed} onChange={e => setAgreed(e.target.checked)} />
      Include private evidence and all proposals
    </label>
    {error && <p role="alert" className="field-error">{error}</p>}
    <Button disabled={!agreed} busy={busy} variant="secondary" onClick={download}>
      <Download size={16} aria-hidden="true" /> Download journal
    </Button>
  </details>;
}

function Workspace({ id }: { id: string }) {
  const { data, setData, error, reload, loading } = useAsync(() => records.show(id), [id]);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [saved, setSaved] = useState("");
  const feedback = useRef<HTMLDivElement>(null);
  const main = useRef<HTMLDivElement>(null);
  const proposals = useRef<HTMLDivElement>(null);
  const focusAfter = useRef("");
  useDocumentTitle(data?.objective ?? "Decision recovery");
  useEffect(() => {
    if (message) feedback.current?.focus();
  }, [message]);

  useEffect(() => {
    const last = focusAfter.current;
    if (last) {
      focusAfter.current = "";
      const section = last === "reveal" || last === "propose" ? proposals : main;
      section.current?.focus();
    }
  }, [data?.head]);

  async function commit(command: Command) {
    if (busy || !data) return false;
    setBusy(true);
    setMessage("");
    try {
      const result = await records.step(data, command);
      focusAfter.current = command.action;
      setData(result);
      setSaved(verbs[command.action] + ". Saved locally.");
      return true;
    } catch (e) {
      setMessage(e instanceof Error ? e.message : "The action could not be saved.");
      return false;
    } finally {
      setBusy(false);
    }
  }

  const props = data && { view: data, busy, commit };
  return (
    <div className="page recovery">
      <Link to="/library/recovery"><ArrowLeft aria-hidden="true" size={16} /> All investigations</Link>
      {loading && <Skeleton />}
      {error && <Callout tone="danger" title="Cannot open this investigation"
        action={<Button onClick={reload}>Retry</Button>}>{error.message}</Callout>}
      {data && props && !loading && !error && <>
        <header className="page-head">
          <div>
            <p className="eyebrow">Experimental · local calculations only</p>
            <h1>{data.objective}</h1>
          </div>
        </header>
        <div className="recovery-meter">
          <span><strong>Revision {data.revision}</strong> · weights {data.weights.join(" / ")}</span>
          <span>Measurements left <strong>{data.remaining.search} of {data.allowance}</strong></span>
          <span>Checks left <strong>{data.remaining.check} of {data.allowance}</strong></span>
        </div>
        <div role="status" className="sr-only">{busy ? "Saving locally…" : saved}</div>
        {message && <div ref={feedback} tabIndex={-1}>
          <Callout tone="danger" title="Action not saved" action={<Button variant="secondary"
            onClick={() => { setMessage(""); void reload(); }}>
            <RefreshCw size={16} aria-hidden="true" /> Refresh
          </Button>}>{message}</Callout>
        </div>}
        <div className="recovery-grid recovery-journal" inert={busy} aria-busy={busy}>
          <div className="recovery-main">
            <Findings view={data} />
            <Screen view={data} />
            <div ref={proposals} tabIndex={-1}>
              <Proposals {...props} key={"proposals-"+data.head} />
            </div>
          </div>
          <div className="recovery-side" ref={main} tabIndex={-1}>
            <Workflow {...props} key={data.head} />
            <Export view={data} key={"export-"+data.head} />
          </div>
          <History view={data} />
        </div>
      </>}
    </div>
  );
}

export function RecoveryJournal() {
  const { id = "" } = useParams();
  return <Workspace id={id} key={id} />;
}
