import { useState, type FormEvent } from "react";
import { CircleCheck, Pause, Play } from "lucide-react";
import { Button, Callout } from "../../components/ui";
import { name, type Actions, type Command, type Journal } from "./model";

function field(event: FormEvent<HTMLFormElement>, label: string) {
  return String(new FormData(event.currentTarget).get(label) ?? "").trim();
}

function Reason({ label, id = "reason" }: { label: string; id?: string }) {
  return <label className="field">{label}
    <textarea name={id} rows={2} maxLength={500} required />
  </label>;
}

function Decision({ view, busy, commit }: Actions) {
  const [choice, setChoice] = useState(view.recommended ?? "");
  const alternatives = view.eligible.filter(k => k !== choice);
  return <>
    <h2>Choose an investigation</h2>
    <p className="recovery-note">The full screen ranks {name(view, view.recommended)} first among
      eligible methods. You can choose a different one.</p>
    {view.rank_sum && <p className="recovery-note">The proposals rank <strong>{name(view, view.rank_sum)}</strong> first
      by the lowest sum of positions. Ties follow the screen order, then method ID.</p>}
    {view.decisions.length > 0 && <p className="recovery-note">Using only the first three deferred
      methods would suggest {view.retained ? name(view, view.retained) : "no eligible method"}.</p>}
    {view.reconsidered.length > 0 && <p className="recovery-verdict">
      Reopened after review · {view.reconsidered.map(k => name(view, k)).join(", ")}</p>}
    <form onSubmit={e => {
      e.preventDefault();
      void commit({ action: "select", method: choice, reason: field(e, "reason") });
    }}>
      <label className="field">Method to investigate
        <select value={choice} onChange={e => setChoice(e.target.value)}>
          {view.eligible.map(k => <option value={k} key={k}>{name(view, k)}</option>)}
        </select>
      </label>
      <Reason label="Selection reason" />
      {alternatives.length > 0 && <p className="recovery-note">This slot defers {alternatives
        .map(k => name(view, k)).join(", ")}. Changes to the evidence will flag the decision for review.</p>}
      <Button busy={busy}>Record decision</Button>
    </form>
  </>;
}

function Audit({ view, busy, commit }: Actions) {
  const affected = view.reviews.filter(r => r.disposition === "reconsider");
  const held = view.reviews.filter(r => r.disposition === "hold");
  return <>
    <h2>Review the correction</h2>
    {held.length > 0 && <p>On hold · {held.map(r => r.subject).join(", ")}</p>}
    {affected.map(r => {
      const decision = view.decisions.find(d => d.id === r.subject);
      return decision && <p key={r.subject + r.change}>
        The decision to choose <strong>{name(view, decision.selected)}</strong> used the earlier evidence.
        {decision.deferred.length > 0 && " It deferred " + decision.deferred.map(k => name(view, k)).join(", ") + "."}
      </p>;
    })}
    <p className="recovery-note">Reviewing these records spends no allowance. Only eligible alternatives
      will reopen. The measurements stay on hold when their source is unavailable.</p>
    <form onSubmit={e => {
      e.preventDefault();
      const submitter = (e.nativeEvent as SubmitEvent).submitter;
      void commit({ action: "review", reason: field(e, "reason"),
        reconsider: submitter?.getAttribute("value") === "reconsider" });
    }}>
      <Reason label="Review reason" />
      <div className="recovery-actions">
        {affected.length > 0 && <Button busy={busy} value="reconsider">Reconsider alternatives</Button>}
        <Button busy={busy} variant={affected.length ? "secondary" : "primary"} value="hold">
          {affected.length ? "Decline reconsideration" : "Acknowledge review"}
        </Button>
      </div>
    </form>
  </>;
}

function MainStep(props: Actions) {
  const { view, busy, commit } = props;
  if (view.paused) return <>
    <h2>Investigation paused</h2>
    <p>{view.pending ? "The pending measurement is still reserved." : "Your last decision is saved."}</p>
    <form onSubmit={e => {
      e.preventDefault();
      void commit({ action: "resume", reason: field(e, "reason") });
    }}>
      <Reason label="Resume reason" />
      <Button busy={busy}><Play size={16} aria-hidden="true" /> Resume investigation</Button>
    </form>
  </>;
  if (view.pending) return <>
    <h2>Check {name(view, view.pending)}</h2>
    {view.stale
      ? <Callout tone="caution" title="Input no longer available">Close this pending work below.
        Its measurement remains spent.</Callout>
      : <>
        <p>Measured sums · <strong>{view.draft?.join(" / ")}</strong></p>
        <p className="recovery-note">A separate SQLite calculation uses the same samples and receives
          no proposed answer. One measurement and one check are already reserved.</p>
        <Button busy={busy} onClick={() => void commit({ action: "verify" })}>
          <CircleCheck size={16} aria-hidden="true" /> Verify with SQLite
        </Button>
      </>}
  </>;
  if (view.reviews.length > 0) return <Audit {...props} />;
  if (view.selected) return <>
    <h2>Measure {name(view, view.selected)}</h2>
    <p>Reserve one measurement and one check. The measured sums stay provisional until you verify them.</p>
    <form onSubmit={e => {
      e.preventDefault();
      const report = field(e, "reported");
      const command: Command = { action: "measure" };
      if (report) command.reported = Number(report);
      void commit(command);
    }}>
      <label className="field">Reported total to check (optional)
        <input type="number" step="1" min={-1e12} max={1e12} name="reported" />
      </label>
      <Button busy={busy}>Measure samples</Button>
    </form>
  </>;
  if (view.steps_left < 2) return <>
    <h2>Journal complete</h2>
    <p>You can still dispute evidence, record a loss of permission and export this investigation.</p>
  </>;
  if (view.remaining.search < 1 || view.remaining.check < 1) return <>
    <h2>Allowance used</h2>
    <p>You can still correct the weights, review the findings and export the journal.</p>
  </>;
  if (!view.eligible.length) return <>
    <h2>No eligible alternatives</h2>
    <p>Each method has been attempted or lacks permission or evidence. Review the method list
      before starting another investigation.</p>
  </>;
  return <Decision {...props} />;
}

function ReasonAction({ busy, commit, action, label, button }: Actions & {
  action: string; label: string; button: string;
}) {
  return <form onSubmit={e => {
    e.preventDefault();
    void commit({ action, reason: field(e, "reason") });
  }}>
    <Reason label={label} />
    <Button variant="secondary" busy={busy}>
      {action === "pause" && <Pause size={16} aria-hidden="true" />} {button}
    </Button>
  </form>;
}

function SourceReview({ view, commit, busy }: Actions) {
  const options = view.methods.filter(m => m.authorized);
  const [chosen, setChosen] = useState("");
  const disputed = options.find(m => m.id === chosen)?.disputed;
  if (!options.length) return null;
  return <details>
    <summary>Dispute or restrict a source</summary>
    <p>Use this when the underlying observations are unreliable or permission has been withdrawn.
      This permanently suspends the method here and preserves the original record.</p>
    <form onSubmit={e => {
      e.preventDefault();
      void commit({ action: field(e, "change"), method: field(e, "method"), reason: field(e, "reason") });
    }}>
      <label className="field">Affected source
        <select name="method" required value={chosen} onChange={e => setChosen(e.target.value)}>
          <option disabled value="">Choose a method</option>
          {options.map(m => <option value={m.id} key={m.id}>{m.label}</option>)}
        </select>
      </label>
      <label className="field">Reason type
        <select name="change" key={chosen}>
          {!disputed && <option value="dispute">Disputed evidence</option>}
          <option value="restrict">Withdrawn permission</option>
        </select>
      </label>
      <Reason label="Source review reason" />
      <Button variant="secondary" busy={busy}>Suspend method</Button>
    </form>
  </details>;
}

function Correction({ view, busy, commit }: Actions) {
  return <details>
    <summary>Correct the weights</summary>
    <p>Enter two whole weights from 0 to 100. A changed mix replaces the earlier weighted claims.
      Confirming the same mix records the audit and keeps current results.</p>
    <form onSubmit={e => {
      e.preventDefault();
      void commit({ action: "correct", weights: [Number(field(e, "a")), Number(field(e, "b"))],
        reason: field(e, "reason") });
    }}>
      <div className="field-row">
        {view.strata.map((s, i) => <label className="field" key={s}>{s} weight
          <input name={i === 0 ? "a" : "b"} type="number" min={0} max={100} step={1}
            defaultValue={view.weights[i]} required />
        </label>)}
      </div>
      <Reason label="Correction reason" />
      <Button busy={busy}>Apply correction</Button>
    </form>
  </details>;
}

export function Workflow(props: Actions) {
  const { view } = props;
  return <section className="recovery-work">
    <p className="eyebrow">Next action</p>
    {view.steps_left <= 3 && <Callout tone="caution" title="Journal capacity">
      {view.steps_left} ordinary actions left. You can finish selected work and resolve reviews at the limit.
    </Callout>}
    <MainStep {...props} />
    {!view.paused && !view.pending && !view.reviews.length && view.steps_left > 0 &&
      <Correction {...props} />}
    <SourceReview {...props} />
    {!view.paused && (view.steps_left > 0 || view.pending) &&
      <details open={view.stale}>
        <summary>{view.steps_left > 0 ? "Pause or close work" : "Close work"}</summary>
        {view.steps_left > 0 &&
          <ReasonAction {...props} action="pause" label="Pause reason" button="Pause investigation" />}
        {view.pending && <>
          <p>Closing keeps the spent measurement and returns the unused check. The attempt
            stays inconclusive.</p>
          <ReasonAction {...props} action="close" label="Closure reason" button="Close measurement" />
        </>}
      </details>}
  </section>;
}

export function Proposals({ view, commit, busy }: Actions) {
  const allowed = view.steps_left > 2 && !view.sealed && !view.paused && view.proposed < 8 && view.eligible.length > 0;
  if (!view.proposed && !allowed) return null;
  return <section>
    <div className="section-head">
      <h2>Research proposals</h2>
      <span className="recovery-note">{view.proposed} {view.sealed ? "revealed" : "sealed"}</span>
    </div>
    {view.proposals.map(p => <article className="recovery-proposal" key={p.author}>
      <h3>{p.author} · revision {p.revision}</h3>
      <p>{p.rank.map(k => name(view, k)).join(" → ")}</p>
      <p>{p.prediction}</p>
      <p className="recovery-note">Alternative · {p.rival}</p>
      <p>{p.reason}</p>
      {p.source_sha256 && <code>{p.source_sha256}</code>}
    </article>)}
    {allowed && <details>
      <summary>Record a proposal</summary>
      <p>Record each researcher’s independent choice before revealing any proposals.
        A decision, changed weights or a suspended source also reveals them. The local owner can inspect all records in an export.</p>
      <form onSubmit={e => {
        e.preventDefault();
        void commit({ action: "propose", author: field(e, "author"), prediction: field(e, "prediction"),
          rival: field(e, "rival"), reason: field(e, "reason"), rank: field(e, "rank").split(/[,\s]+/) });
      }}>
        <label className="field">Researcher<input name="author" maxLength={500} required /></label>
        <label className="field">Method IDs in preferred order
          <input name="rank" defaultValue={view.eligible.join(", ")} required />
        </label>
        <Reason label="Predicted result" id="prediction" />
        <Reason label="Competing explanation" id="rival" />
        <Reason label="Proposal rationale" />
        <Button variant="secondary" busy={busy}>Seal proposal</Button>
      </form>
    </details>}
    {view.proposed > 0 && !view.sealed && !view.paused &&
      <Button variant="secondary" busy={busy} onClick={() => void commit({ action: "reveal" })}>
        Reveal proposals
      </Button>}
  </section>;
}
