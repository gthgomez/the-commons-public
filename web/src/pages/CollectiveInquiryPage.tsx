import { type ReactNode, useEffect, useMemo, useState } from "react";
import { Link, useParams } from "react-router-dom";
import {
  AlertTriangle, ArrowLeft, ArrowRight, Check, CircleStop, Download, FlaskConical,
  Pause, Play, RefreshCw, ShieldCheck, Users, Wrench,
} from "lucide-react";
import { api, ApiError, request } from "../api";
import { useAsync, useDocumentTitle } from "../hooks";
import { formatDate, newIdempotencyKey, relativeTime, truncate } from "../format";
import { Button, Callout, EmptyState, Skeleton, StateBadge } from "../components/ui";
import { useToast } from "../components/Toast";
import type {
  CollectiveArtifact, CollectiveDetail, CollectiveParticipant, CollectiveRun,
} from "../types";

const ACTIVE = new Set(["launching", "running", "pausing", "stopping"]);

function expiryActive(value: CollectiveDetail["inquiry"]["preflight"], configHash: string) {
  if (!value || value.config_sha256 !== configHash) return false;
  const expiry = Date.parse(value.expires_at);
  return Number.isFinite(expiry) && expiry > Date.now();
}

function emptyForm(inquiry: CollectiveDetail["inquiry"]) {
  return {
    question: inquiry.question,
    title: inquiry.title,
    charter: inquiry.charter,
    maxCalls: inquiry.max_calls,
    participants: inquiry.participants.map((row) => ({ ...row })),
  };
}

export function CollectiveInquiryPage() {
  const { inquiryId = "" } = useParams();
  const { notify } = useToast();
  const detail = useAsync<CollectiveDetail>(() => api.collectiveInquiry(inquiryId), [inquiryId]);
  const data = detail.data;
  const inquiry = data?.inquiry;
  const run = data?.run;
  const round = data?.round;
  const active = Boolean(run && ACTIVE.has(run.state));
  const [edits, setEdits] = useState<ReturnType<typeof emptyForm> | null>(null);
  const form = edits ?? (inquiry ? emptyForm(inquiry) : null);
  const dirty = edits !== null;
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [announcement, setAnnouncement] = useState("");
  const [confirm, setConfirm] = useState({ scope: false, privacy: false, allowance: false, provider: false });
  const [showAdvanced, setShowAdvanced] = useState(false);

  useDocumentTitle(inquiry?.title || "Collective inquiry");

  useEffect(() => {
    setEdits(null);
    setConfirm({ scope: false, privacy: false, allowance: false, provider: false });
  }, [inquiry?.id, inquiry?.version]);

  useEffect(() => {
    if (!active) return;
    const timer = window.setInterval(() => { void detail.reload(); }, 1500);
    return () => window.clearInterval(timer);
  }, [active, detail.reload]);

  useEffect(() => {
    if (!run) return;
    if (run.state === "running") setAnnouncement("The collective round is running. Each proposal is withheld until all peers commit one.");
    else if (run.state === "paused") setAnnouncement("The collective round is paused at a safe stage boundary.");
    else if (run.state === "stopped") setAnnouncement("The collective round stopped. Committed work is preserved.");
    else if (run.state === "completed") setAnnouncement("The collective round completed. Findings remain unverified agent reports.");
    else if (run.state === "blocked" || run.state === "failed") setAnnouncement("The collective round needs attention. Committed work is preserved.");
  }, [run?.state]);

  const preflightFresh = Boolean(
    inquiry && inquiry.preflight && expiryActive(inquiry.preflight, data?.summary.charter_sha256 || "")
  );
  const preflightExpired = Boolean(
    inquiry?.preflight && !preflightFresh
  );
  const allConfirmed = Object.values(confirm).every(Boolean);
  const canApprove = Boolean(preflightFresh && allConfirmed && !dirty && !active && !busy);
  const canStart = Boolean(inquiry?.approved && preflightFresh && !dirty && !active && !busy);
  const grouped = useMemo(() => {
    const groups: Record<string, CollectiveArtifact[]> = { proposal: [], critique: [], finding: [] };
    for (const artifact of round?.artifacts || []) (groups[artifact.kind] ||= []).push(artifact);
    return groups;
  }, [round]);

  function edit(patch: Partial<NonNullable<typeof form>>) {
    if (form) setEdits({ ...form, ...patch });
    setConfirm({ scope: false, privacy: false, allowance: false, provider: false });
  }

  function editParticipant(index: number, patch: Partial<CollectiveParticipant>) {
    if (!form) return;
    const participants = form.participants.map((row, position) =>
      position === index ? { ...row, ...patch } : row);
    edit({ participants });
  }

  async function act(name: string, action: () => Promise<unknown>, success?: string) {
    setBusy(name);
    setError(null);
    try {
      await action();
      await detail.reload();
      if (success) notify(success, "success");
    } catch (caught) {
      const message = caught instanceof ApiError ? caught.message
        : caught instanceof Error ? caught.message : "The collective action failed.";
      setError(message);
      notify(message, "danger");
    } finally {
      setBusy(null);
    }
  }

  async function save() {
    if (!inquiry || !form) return;
    setBusy("save");
    setError(null);
    try {
      await api.updateCollective(inquiry.id, {
        version: inquiry.version,
        question: form.question,
        title: form.title,
        charter: form.charter,
        max_calls: Number(form.maxCalls),
        participants: form.participants,
      });
      await detail.reload();
      notify("Collective scope saved. Check the provider before approving.", "success");
    } catch (caught) {
      const message = caught instanceof ApiError ? caught.message : "The collective scope could not be saved.";
      setError(message);
      notify(message, "danger");
    } finally {
      setBusy(null);
    }
  }

  async function preflight() {
    if (!inquiry) return;
    if (dirty) {
      setError("Save the current scope before checking the provider.");
      return;
    }
    await act("preflight", () => api.preflightCollective(inquiry.id),
      "Provider and included usage checked. Review the confirmations.");
  }

  async function approve() {
    if (!inquiry) return;
    await act("approve", () => api.approveCollective(inquiry.id, inquiry.version),
      "Collective scope approved. Starting will dispatch the round.");
  }

  async function start() {
    if (!inquiry) return;
    await act("start", () => api.startCollective(inquiry.id, newIdempotencyKey()),
      "Collective round started.");
  }

  async function resume() {
    if (!inquiry) return;
    if (!preflightFresh) {
      setError("Check the provider again before resuming; the previous preflight is stale or expired.");
      return;
    }
    await act("resume", () => api.resumeCollective(inquiry.id), "Collective round resumed.");
  }

  if (detail.loading && !data) return <div className="page"><Skeleton lines={8} /></div>;
  if ((detail.error && !data) || !data || !inquiry || !form) {
    return (
      <div className="page page--narrow">
        <Callout tone="danger" title="This collective inquiry could not be opened">
          {detail.error instanceof ApiError ? detail.error.message : "The inquiry may have been removed."}
        </Callout>
        <Link to="/collective" className="text-link"><ArrowLeft size={15} /> Back to the collective</Link>
      </div>
    );
  }

  // A crash may leave a missing or stale run summary. A durable, unsettled
  // attempt always takes priority over that summary when offering recovery.
  const open = round?.round.status === "open" && !active;
  const uncertain = open && round?.attempts.some(attempt => attempt.status === "started");
  const state = uncertain ? "needs_reconciliation" : run?.state || data.summary.state;
  const recovery = uncertain ? (
    <Button variant="secondary" onClick={() => act("reconcile", () => api.reconcileCollective(inquiry.id), "Reconciliation checked.")} busy={busy === "reconcile"}>
      <Wrench size={15} aria-hidden="true" /> Reconcile
    </Button>
  ) : open && inquiry.approved && ["paused", "stopped", "interrupted"].includes(state) ? (
    <Button size="sm" onClick={resume} busy={busy === "resume"}>
      <Play size={16} aria-hidden="true" /> Resume
    </Button>
  ) : null;
  const hasRound = Boolean(round);
  const needsApproval = round?.round.status === "open" && !active && !inquiry.approved;

  const consent = (<>
    <fieldset className="confirmations">
      <legend>Before approving</legend>
      {([
        ["scope", "I reviewed the collective question, participants and protocol charter."],
        ["privacy", "I understand the question, charter, shared sources and participant contributions go to the configured provider."],
        ["allowance", "I understand the cap is model calls, not a dollar or token guarantee."],
        ["provider", "I authorize this collective inquiry to use my existing provider sign-in."],
      ] as const).map(([key, label]) => (
        <label key={key} className="check">
          <input type="checkbox" checked={confirm[key]}
            onChange={(event) => setConfirm((current) => ({ ...current, [key]: event.target.checked }))} />
          <span>{label}</span>
        </label>
      ))}
    </fieldset>
      <Button variant="secondary" onClick={approve} disabled={!canApprove} busy={busy === "approve"}>
        <Check size={16} aria-hidden="true" /> Approve this collective scope
      </Button>
  </>);

  return (
    <div className="page page--collective">
      <p className="sr-only" role="status" aria-live="polite">{announcement}</p>
      {uncertain && <div className="change-note" role="status">
        <strong>A turn may have run. No replacement has started.</strong>
        <p>Reconcile checks available history. The reservation remains charged. You can also leave this work paused.</p>
        {round?.attempts.filter(a=>a.status==="started").map(attempt=><details key={attempt.id}>
          <summary>Review replacement for {attempt.author} · {attempt.phase}</summary>
          <p>This creates a separate draft. A fresh allowance and approval will be needed. The original stays unresolved.</p>
          <Button variant="secondary" onClick={()=>act("replacement", async()=>{
            const next=await request<{id:string}>(`/api/collective/${inquiry.id}/replacement`,{
              method:"POST",body:JSON.stringify({new_draft:true,attempt:attempt.id})});
            window.location.assign("/collective/"+next.id);
          })}>Create replacement draft</Button>
        </details>)}
      </div>}
      <div className="project-head">
        <div className="project-head__top">
          <Link to="/collective" className="text-link"><ArrowLeft size={15} aria-hidden="true" /> The collective</Link>
          <div className="project-head__actions">
            {hasRound && round && !round.proposal_barrier_open ? (
              <a className="button button--quiet button--sm" href={api.collectiveExportUrl(inquiry.id)} download>
                <Download size={15} aria-hidden="true" /> Export round
              </a>
            ) : null}
            {active && !run?.stop_requested ? (
              <Button size="sm" variant="secondary" onClick={() => act("pause", () => api.pauseCollective(inquiry.id), "Pause requested.")} busy={busy === "pause"}>
                <Pause size={15} aria-hidden="true" /> Pause
              </Button>
            ) : null}
            {active ? (
              <Button size="sm" variant="danger" onClick={() => act("stop", () => api.stopCollective(inquiry.id), "Stop requested.")} busy={busy === "stop"}>
                <CircleStop size={15} aria-hidden="true" /> Stop
              </Button>
            ) : null}
            {recovery}
            {!hasRound && preflightFresh ? (
              <Button size="sm" onClick={start} disabled={!canStart} busy={busy === "start"}>
                <Play size={15} aria-hidden="true" /> Start collective
              </Button>
            ) : null}
          </div>
        </div>
        <div className="project-head__title">
          <div>
            <div className="project-head__badges">
              <StateBadge state={state} />
              <span className="badge badge--demo"><FlaskConical size={13} aria-hidden="true" /> Experimental</span>
              {inquiry.approved ? <span className="badge badge--accent">Scope approved</span> : null}
            </div>
            <h1>{form.title || "Collective inquiry"}</h1>
            <p className="project-head__question">{form.question}</p>
          </div>
          <div className="project-head__metrics" aria-label="Collective run summary">
            <div><span>Calls</span><strong>{round?.accounting.calls ?? 0}/{inquiry.max_calls}</strong></div>
            <div><span>Peers</span><strong>{inquiry.participants.length}</strong></div>
            <div><span>Tokens</span><strong>{round ? `${round.accounting.prompt_tokens + round.accounting.completion_tokens}` : "—"}</strong></div>
          </div>
        </div>
        {data.sample ? <p className="banner banner--sample">Simulated sample — no provider dispatch occurred.</p> : null}
        {run?.error ? (
          <Callout tone={run.state === "failed" || run.state === "blocked" ? "danger" : "caution"}
            title={run.state === "failed" ? "The collective round failed" : run.state === "blocked" ? "The collective round needs attention" : "Run note"}>
            {run.error} Committed work remains in the local ledger.
          </Callout>
        ) : null}
        {error ? <Callout tone="danger" title="Action did not complete">{error}</Callout> : null}
      </div>

      {Boolean(inquiry.evidence?.length) && (
        <section className="panel" aria-labelledby="collective-packet">
          <h2 id="collective-packet">Shared evidence</h2>
          <p>Every participant receives these same sources at every stage. Shared sources can lead
            peers to the same error. Their agreement cannot establish independent replication.</p>
          {inquiry.evidence?.map((row, index) =>
            <details key={index} className="advanced">
              <summary>S{index + 1} · {row.title}</summary>
              <p style={{whiteSpace:"pre-wrap", overflowWrap:"anywhere"}}>{row.text}</p>
            </details>
          )}
          <p className="field__help">To change these sources, create a new inquiry. Exports include the full packet.</p>
        </section>
      )}
      {needsApproval && (
        <section className="panel" aria-labelledby="review-frozen">
          <h2 id="review-frozen">Review the frozen scope before resuming</h2>
          <p>Approval is required again. Check the provider below, then review the charter and peers.
            Approval alone sends no research request.</p>
          <p style={{whiteSpace:"pre-wrap"}}>{inquiry.charter}</p>
          <ul>{inquiry.participants.map(peer => <li key={peer.id}>
            {peer.name} · {peer.model} · {peer.effort} · {peer.perspective}
          </li>)}</ul>
          {consent}
        </section>
      )}
      {!hasRound ? (
        <div className="scope-grid">
          <div className="scope-main">
            <section className="panel" aria-labelledby="collective-scope-heading">
              <div className="panel__head">
                <h2 id="collective-scope-heading">1. The collective question</h2>
                <span className="muted">{dirty ? "Unsaved changes" : "Saved"}</span>
              </div>
              <label className="field">
                <span className="field__label">Research question</span>
                <textarea rows={3} maxLength={4000} value={form.question}
                  onChange={(event) => edit({ question: event.target.value })} />
              </label>
              <label className="field">
                <span className="field__label">Working title</span>
                <input value={form.title} maxLength={200}
                  onChange={(event) => edit({ title: event.target.value })} />
              </label>
            </section>

            <section className="panel" aria-labelledby="collective-participants-heading">
              <div className="panel__head">
                <h2 id="collective-participants-heading">2. Participants</h2>
                <span className="muted">Equal standing</span>
              </div>
              <p className="panel__lede">
                Two or more peers with independent contexts. Same-model peers are allowed; they are not
                independent model families. Each participant first proposes without seeing the other.
              </p>
              {form.participants.map((participant, index) => (
                <div className="participant-row" key={participant.id}>
                  <label className="field">
                    <span className="field__label">Name</span>
                    <input value={participant.name} maxLength={80}
                      onChange={(event) => editParticipant(index, { name: event.target.value })} />
                  </label>
                  <label className="field">
                    <span className="field__label">Model</span>
                    <input value={participant.model} maxLength={128}
                      onChange={(event) => editParticipant(index, { model: event.target.value })} />
                  </label>
                  <label className="field">
                    <span className="field__label">Effort</span>
                    <input value={participant.effort} maxLength={32}
                      onChange={(event) => editParticipant(index, { effort: event.target.value })} />
                  </label>
                </div>
              ))}
              <Callout tone="info" title="Independent proposal barrier">
                The interface withholds every first-round proposal until all participants have committed
                one. Peer critiques are generated only after that barrier.
              </Callout>
            </section>

            <section className="panel" aria-labelledby="collective-charter-heading">
              <div className="panel__head">
                <h2 id="collective-charter-heading">3. Protocol charter</h2>
                <span className="muted">Frozen when approved</span>
              </div>
              <label className="field">
                <span className="field__label">Charter</span>
                <textarea rows={12} maxLength={12000} value={form.charter}
                  onChange={(event) => edit({ charter: event.target.value })} />
                <span className="field__help">{form.charter.length}/12,000 characters. The hard call cap is enforced by the server.</span>
              </label>
            </section>

            <section className="panel" aria-labelledby="collective-limits-heading">
              <div className="panel__head">
                <h2 id="collective-limits-heading">4. Limits</h2>
                <span className="muted">Hard dispatch cap</span>
              </div>
              <label className="field">
                <span className="field__label">Maximum model calls</span>
                <input type="number" min={3 * form.participants.length} max={24}
                  value={form.maxCalls}
                  onChange={(event) => edit({ maxCalls: Number(event.target.value) })} />
                <span className="field__help">
                  A full round uses {form.participants.length * 3} calls: one proposal, one critique and
                  one finding per participant. A call is not a dollar or token guarantee.
                </span>
              </label>
              <div className="button-row">
                <Button variant="secondary" onClick={save} busy={busy === "save"} disabled={!dirty}>
                  Save scope
                </Button>
              </div>
            </section>

            <section className="panel" aria-labelledby="collective-authorize-heading">
              <div className="panel__head">
                <h2 id="collective-authorize-heading">5. Check and authorize</h2>
                <span className="muted">Server-validated</span>
              </div>
              <div className={`preflight-card ${preflightFresh ? "preflight-card--ok" : ""}`}>
                <div>
                  <strong>
                    {preflightFresh ? "Provider and included usage checked"
                      : preflightExpired ? "Provider check expired or stale"
                        : "Provider not checked yet"}
                  </strong>
                  <p>
                    {preflightFresh
                      ? `Valid for this exact scope until ${new Date(String(inquiry.preflight?.expires_at)).toLocaleTimeString()}.`
                      : preflightExpired
                        ? "The previous check no longer matches this scope. Check again before approving."
                        : "Preflight reads account type, included usage and model availability. It starts no model turn."}
                  </p>
                </div>
                <Button variant="secondary" size="sm" onClick={preflight} busy={busy === "preflight"} disabled={dirty}>
                  {preflightFresh ? "Check again" : "Check provider & usage"}
                </Button>
              </div>
              {consent}
              <div className="button-row button-row--end">
                <Button onClick={start} disabled={!canStart} busy={busy === "start"}>
                  <Play size={16} aria-hidden="true" /> Start collective
                </Button>
              </div>
              {!canStart ? (
                <p className="field__help">
                  Save, check the provider, approve the exact scope and keep the form clean to enable start.
                </p>
              ) : null}
            </section>
          </div>

          <aside className="scope-aside" aria-label="Collective scope summary">
            <div className="summary-card">
              <h2>What will happen</h2>
              <ol className="steps">
                <li><span>1</span><div><strong>Preflight</strong><p>Check included usage and each participant model. No turn starts.</p></div></li>
                <li><span>2</span><div><strong>Independent proposals</strong><p>Each peer proposes without seeing the other&apos;s same-round proposal.</p></div></li>
                <li><span>3</span><div><strong>Rotating critique</strong><p>Each participant critiques one peer and receives one critique.</p></div></li>
                <li><span>4</span><div><strong>Findings</strong><p>Each participant records its own finding, limitations and next question.</p></div></li>
                <li><span>5</span><div><strong>Round record</strong><p>Committed artifacts, dissent and failed attempts remain in the ledger.</p></div></li>
              </ol>
            </div>
            <div className="summary-card">
              <h2>Data and privacy</h2>
              <ul className="summary-list">
                <li><ShieldCheck size={15} aria-hidden="true" /> Local-only browser session</li>
                <li><Users size={15} aria-hidden="true" /> No web, shell or credential tools</li>
                <li><AlertTriangle size={15} aria-hidden="true" /> Findings are unverified agent reports</li>
              </ul>
            </div>
            <div className="summary-card summary-card--quiet">
              <h2>Advanced</h2>
              <button type="button" className="text-link" onClick={() => setShowAdvanced((value) => !value)}>
                {showAdvanced ? "Hide" : "Show"} participant perspectives
              </button>
              {showAdvanced ? form.participants.map((participant, index) => (
                <label className="field" key={participant.id}>
                  <span className="field__label">{participant.name} perspective</span>
                  <textarea rows={3} value={participant.perspective || ""}
                    onChange={(event) => editParticipant(index, { perspective: event.target.value })} />
                </label>
              )) : null}
            </div>
            <p className="scope-aside__meta">
              Inquiry {inquiry.id} · v{inquiry.version} · {inquiry.participants.length} peers
            </p>
          </aside>
        </div>
      ) : (
        <CollectiveRoundView
          data={data}
          run={run}
          grouped={grouped}
          busy={busy}
          preflightFresh={preflightFresh}
          onPreflight={preflight}
          onPause={() => act("pause", () => api.pauseCollective(inquiry.id), "Pause requested.")}
          onStop={() => act("stop", () => api.stopCollective(inquiry.id), "Stop requested.")}
          recovery={recovery}
          announcement={announcement}
        />
      )}
    </div>
  );
}

function CollectiveRoundView({
  data, run, grouped, busy, preflightFresh, onPreflight, onPause, onStop, recovery, announcement,
}: {
  data: CollectiveDetail;
  run: CollectiveRun | null | undefined;
  grouped: Record<string, CollectiveArtifact[]>;
  busy: string | null;
  preflightFresh: boolean;
  onPreflight: () => void;
  onPause: () => void;
  onStop: () => void;
  recovery: ReactNode;
  announcement: string;
}) {
  const round = data.round!;
  const participants = round.participants;
  const costsKnown = round.accounting.unknown_costs === 0 && round.accounting.reported_cost_usd !== null;
  const active = Boolean(run && ACTIVE.has(run.state));
  const dissent = useMemo(() => {
    const rows: Array<{ author: string; kind: string; text: string }> = [];
    for (const artifact of round.artifacts) {
      if (artifact.kind === "critique") {
        for (const key of ["strongest_objection", "alternative_explanation"]) {
          const text = artifact.payload[key];
          if (typeof text === "string" && text.trim()) rows.push({ author: artifact.author, kind: key.replaceAll("_", " "), text });
        }
      }
      if (artifact.kind === "finding") {
        for (const key of ["limitations", "negative_results", "alternatives"]) {
          const text = artifact.payload[key];
          if (typeof text === "string" && text.trim()) rows.push({ author: artifact.author, kind: key.replaceAll("_", " "), text });
        }
      }
    }
    return rows;
  }, [round.artifacts]);

  return (
    <div className="collective-layout">
      <div className="collective-main">
        <section className="panel" aria-labelledby="collective-run-heading">
          <div className="panel__head">
            <h2 id="collective-run-heading">Round status</h2>
            <span className="muted">{round.round.status}</span>
          </div>
          <p className="sr-only" role="status" aria-live="polite">{announcement}</p>
          <div className="protocol-grid">
            <div><strong>Calls</strong><p>{round.accounting.calls}/{round.round.max_calls ?? "?"}</p></div>
            <div><strong>Accepted / failed</strong><p>{round.accounting.accepted} / {round.accounting.failed}</p></div>
            <div><strong>Provider cost</strong><p>{costsKnown ? `$${round.accounting.reported_cost_usd!.toFixed(6)}` : "unknown"}</p></div>
          </div>
          <div className="button-row">
            {active ? (
              <>
                <Button variant="secondary" onClick={onPause} busy={busy === "pause"}><Pause size={15} /> Pause</Button>
                <Button variant="danger" onClick={onStop} busy={busy === "stop"}><CircleStop size={15} /> Stop</Button>
              </>
            ) : null}
            {recovery}
          </div>
          {!active && round.round.status === "open" ? (
            <div className={`preflight-card ${preflightFresh ? "preflight-card--ok" : ""}`}>
              <div>
                <strong>{preflightFresh ? "Provider check is current" : "Provider check is stale or expired"}</strong>
                <p>
                  Resuming reuses the same frozen scope. Refresh the provider check without changing
                  the round or its committed artifacts.
                </p>
              </div>
              <Button variant="secondary" size="sm" onClick={onPreflight} busy={busy === "preflight"}>
                {preflightFresh ? "Check again" : "Check provider & usage"}
              </Button>
            </div>
          ) : null}
          {round.proposal_barrier_open ? (
            <p className="field__help">
              Export unlocks once every participant has committed a first proposal. The
              barrier protects independent agenda formation.
            </p>
          ) : null}
          <p className="field__help">
            A pause settles between stages. A stop interrupts the active turn where supported and keeps
            the round open. Resume never repeats committed artifacts.
          </p>
        </section>

        <section className="report-section" aria-labelledby="collective-proposals-heading">
          <div className="section-head">
            <h2 id="collective-proposals-heading">Independent proposals</h2>
            <span className="muted">{round.proposal_count}/{round.proposal_expected} committed</span>
          </div>
          {round.proposal_barrier_open ? (
            <Callout tone="info" title="Proposals are still withheld">
              The first-round proposal barrier is open. Every participant must commit a proposal before
              any same-round proposal content is shown. This protects independent agenda formation.
            </Callout>
          ) : grouped.proposal?.length ? (
            <div className="collective-cards">
              {grouped.proposal.map((artifact) => (
                <ArtifactCard key={artifact.id} artifact={artifact} />
              ))}
            </div>
          ) : <p className="muted">No proposals are committed yet.</p>}
        </section>

        <section className="report-section" aria-labelledby="collective-critiques-heading">
          <div className="section-head">
            <h2 id="collective-critiques-heading">Peer critiques</h2>
            <span className="muted">{grouped.critique?.length || 0}</span>
          </div>
          {grouped.critique?.length ? (
            <div className="collective-cards">
              {grouped.critique.map((artifact) => (
                <ArtifactCard key={artifact.id} artifact={artifact} />
              ))}
            </div>
          ) : <p className="muted">No peer critiques are committed yet.</p>}
        </section>

        <section className="report-section" aria-labelledby="collective-findings-heading">
          <div className="section-head">
            <h2 id="collective-findings-heading">Findings</h2>
            <span className="muted">{grouped.finding?.length || 0}</span>
          </div>
          <p className="field__help">
            Every finding is an unverified agent report. A quotation check only locates the claim
            in a peer’s result and the words in a shared source. The interpretation, factual accuracy
            and any uncited statements remain unchecked.
          </p>
          {grouped.finding?.length ? (
            <div className="collective-cards">
              {grouped.finding.map((artifact) => (
                <ArtifactCard key={artifact.id} artifact={artifact} finding evidence={data.inquiry.evidence} />
              ))}
            </div>
          ) : <p className="muted">No findings are committed yet.</p>}
        </section>

        <section className="report-section" aria-labelledby="collective-dissent-heading">
          <div className="section-head">
            <h2 id="collective-dissent-heading">Dissent and uncertainty</h2>
            <span className="muted">{dissent.length}</span>
          </div>
          {dissent.length ? (
            <div className="claim-list">
              {dissent.map((row, index) => (
                <article key={`${row.author}-${row.kind}-${index}`} className="collective-dissent">
                  <span className="tag">{row.kind}</span>
                  <strong>{row.author}</strong>
                  <p>{truncate(row.text, 900)}</p>
                </article>
              ))}
            </div>
          ) : <p className="muted">No dissent or uncertainty has been recorded yet.</p>}
        </section>

        <section className="report-section" aria-labelledby="collective-attempts-heading">
          <div className="section-head">
            <h2 id="collective-attempts-heading">Attempts and provider usage</h2>
            <span className="muted">{round.attempts.length}</span>
          </div>
          {round.attempts.length ? (
            <div className="table-wrap">
              <table className="data-table">
                <caption className="sr-only">Collective call attempts</caption>
                <thead>
                  <tr><th scope="col">Phase</th><th scope="col">Author</th><th scope="col">Status</th><th scope="col">Tokens</th><th scope="col">Cost</th></tr>
                </thead>
                <tbody>
                  {round.attempts.map((attempt) => (
                    <tr key={attempt.id}>
                      <td>{attempt.phase}</td>
                      <td>{participants.find((row) => row.id === attempt.author)?.name || attempt.author}</td>
                      <td><span className={`badge badge--${attempt.status === "completed" ? "supported" : attempt.status === "failed" ? "danger" : "caution"}`}>{attempt.status}</span></td>
                      <td>{(attempt.prompt_tokens || 0) + (attempt.completion_tokens || 0)}</td>
                      <td>{attempt.reported_cost_usd === null || attempt.reported_cost_usd === undefined ? "unknown" : `$${attempt.reported_cost_usd.toFixed(6)}`}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : <p className="muted">No calls yet.</p>}
          <p className="field__help">
            Calls missing a provider-reported cost remain unknown; they are never presented as $0.
          </p>
        </section>

        <details className="advanced">
          <summary><RefreshCw size={16} aria-hidden="true" /> Recorded events</summary>
          <ul className="event-list">
            {round.events.slice(-40).map((event, index) => (
              <li key={`${String(event.seq || index)}`}>
                <span>{String(event.event_type || event.action || "event")}</span>
                <span className="muted">{String(event.created_at || event.at || "")}</span>
              </li>
            ))}
          </ul>
        </details>
      </div>

      <aside className="collective-aside">
        <div className="summary-card">
          <h2>Round identity</h2>
          <dl className="facts">
            <div><dt>Round</dt><dd>{round.round.id}</dd></div>
            <div><dt>Status</dt><dd>{round.round.status}</dd></div>
            <div><dt>Created</dt><dd>{formatDate(round.round.created_at)}</dd></div>
            <div><dt>Completed</dt><dd>{round.round.completed_at ? formatDate(round.round.completed_at) : "—"}</dd></div>
            <div><dt>Max calls</dt><dd>{round.round.max_calls ?? "?"}</dd></div>
            <div><dt>Web search</dt><dd>{round.round.web_search ? "enabled" : "disabled"}</dd></div>
          </dl>
        </div>
        <div className="summary-card summary-card--quiet">
          <h2>What this is not</h2>
          <p>
            Completion, agreement or a clean run does not establish scientific truth. Findings are
            agent reports; a source label supplied by a model is unchecked. No superiority over a solo
            investigator is claimed.
          </p>
        </div>
      </aside>
    </div>
  );
}

function ArtifactCard({ artifact, finding = false, evidence = [] }: {
  artifact: CollectiveArtifact;
  finding?: boolean;
  evidence?: CollectiveDetail["inquiry"]["evidence"];
}) {
  return (
    <article className="collective-card">
      <div className="section-head">
        <span className="tag">{artifact.kind}</span>
        <span className="muted">{artifact.author}</span>
      </div>
      {finding ? <span className="badge badge--unknown">Unverified agent report</span> : null}
      {Object.entries(artifact.payload).filter(([key]) => !["sources", "origin", "citations", "verification", "search_query"].includes(key)).map(([key, value]) => (
        <div key={key} className="collective-field">
          <h4>{key.replaceAll("_", " ")}</h4>
          <p>{String(value)}</p>
        </div>
      ))}
      {typeof artifact.payload.search_query === "string" &&
        <div className="collective-field">
          <h4>Suggested search · never sent</h4>
          <p>{artifact.payload.search_query}</p>
          <p className="field__help">Review for private details before using any terms in a new search.</p>
        </div>}
      {finding && <div className="collective-field">
        <h4>Citation checks</h4>
        {artifact.checks?.length ? artifact.checks.map(({claim, quote, source, status, span}, index) => {
          const row = evidence[Number(source.slice(1)) - 1];
          const start = row?.text.indexOf(quote) ?? -1;
          return <div key={index}>
            <p>{claim}</p>
            {span && row && start >= 0 ? <details>
              <summary>{source} · Quotation located · Read in context</summary>
              <strong>{row.title}</strong>
              <p style={{whiteSpace:"pre-wrap", overflowWrap:"anywhere"}}>
                {row.text.slice(0, start)}<mark>{quote}</mark>{row.text.slice(start + quote.length)}
              </p>
              <p className="field__help">UTF-8 bytes [{span.start_byte}, {span.end_byte}) · SHA-256 {span.sha256}</p>
            </details> : <p>Unchecked · {status.replaceAll("_", " ")} · {source} · “{quote}”</p>}
          </div>;
        }) : <p>No packet citations supplied.</p>}
      </div>}
      {artifact.target ? <p className="field__help">Targets {artifact.target}</p> : null}
      {finding && Array.isArray(artifact.payload.sources) && artifact.payload.sources.length ? (
        <div className="collective-field">
          <h4>Agent-reported, unchecked sources</h4>
          <ul className="source-list source-list--compact">
            {(artifact.payload.sources as Array<Record<string, unknown>>).map((source, index) => (
              <li key={`${String(source.url)}-${index}`}>
                <span>{String(source.url)}</span>
                <span>{truncate(String(source.supports || ""), 240)}</span>
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </article>
  );
}
