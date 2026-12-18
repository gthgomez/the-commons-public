import { useEffect, useMemo, useRef, useState, type KeyboardEvent as ReactKeyboardEvent } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import {
  ArrowLeft, ArrowRight, Check, CircleStop, Download, FileText, GitBranch,
  Play, RefreshCw, ShieldCheck, Timer, Wrench,
} from "lucide-react";
import { api, ApiError } from "../api";
import { useDocumentTitle } from "../hooks";
import { formatDate, formatDuration, newIdempotencyKey } from "../format";
import { useProject } from "../useProject";
import type { Claim, ProjectSummary } from "../types";
import { ActivityView } from "../components/ActivityView";
import { Composer } from "../components/Composer";
import { EvidenceInspector } from "../components/EvidenceInspector";
import { PerspectivesView } from "../components/PerspectivesView";
import { ReportView } from "../components/ReportView";
import { Button, Callout, EmptyState, EvidenceBadge, Skeleton, StateBadge } from "../components/ui";
import { useToast } from "../components/Toast";

type Tab = "report" | "activity" | "evidence" | "perspectives";

export function ProjectPage() {
  const { projectId = "" } = useParams();
  const navigate = useNavigate();
  const { notify } = useToast();
  const { snapshot, report, events, run, stream, refreshAll } = useProject(projectId);
  const [tab, setTab] = useState<Tab>("report");
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [selectedClaim, setSelectedClaim] = useState<Claim | null>(null);
  const [selectedSource, setSelectedSource] = useState<string | null>(null);
  const [inspector, setInspector] = useState(false);
  const [verified, setVerified] = useState<{ qualification_receipts_reproduced: number; checked_at: string } | null>(null);
  const [selectedRound, setSelectedRound] = useState<number | null>(null);
  const [announcement, setAnnouncement] = useState("");
  const [followUp, setFollowUp] = useState("");
  const [carry, setCarry] = useState<Record<string,string>>({});
  async function selectSource(id:string, digest:string) {
    setError(null);
    setBusy("carry");
    try {
      const source = await api.source(projectId,id);
      if(source.sha256 !== digest || typeof source.text!=="string" || source.truncated || !source.text.trim())
        throw new Error("The complete source is unavailable. Supply a reviewed excerpt instead.");
      setCarry(current=>({...current,[id+"-"+digest+".txt"]:source.text as string}));
    } catch(e) { setError(e instanceof Error ? e.message : "Could not read the parent source."); }
    finally { setBusy(null); }
  }
  const tabRefs = useRef<Record<Tab, HTMLButtonElement | null>>({
    report: null, activity: null, evidence: null, perspectives: null,
  });
  const project = snapshot.data?.project;
  useDocumentTitle(project?.title || "Investigation");

  const facts = report.data?.accounting;
  const latest = report.data?.latest;
  const visibleRound = report.data?.rounds.find((item) => item.round === selectedRound) || latest || null;
  const activeRun = run && ["launching", "running", "pausing", "stopping"].includes(run.state);
  const state = activeRun ? run?.state : project?.state;

  useEffect(() => {
    if (!project) return;
    if (run?.state === "paused") setAnnouncement("Investigation paused. Recorded work is preserved.");
    else if (run?.state === "stopped" || project.state === "stopped") setAnnouncement("Investigation stopped. Recorded work is preserved.");
    else if (run?.state === "needs_reconciliation") setAnnouncement("An earlier provider attempt needs reconciliation.");
    else if (run?.state === "blocked" || project.state === "blocked") setAnnouncement("Investigation needs attention and will not continue without a decision.");
    else if (project.state === "completed") setAnnouncement("Investigation completed. The reviewed report is available.");
    else if (project.state === "exhausted") setAnnouncement("The registered allowance is exhausted. The record remains available.");
    else if (run?.state === "running" && !announcement) setAnnouncement("Investigation running. Activity is recorded in the local ledger.");
  }, [project?.state, run?.state]);

  const inspectClaim = (claim: Claim) => {
    setSelectedClaim(claim);
    setSelectedSource(claim.claim?.source || null);
    setInspector(true);
  };
  const inspectSource = (sourceId: string) => {
    setSelectedClaim(null);
    setSelectedSource(sourceId);
    setInspector(true);
  };

  async function act(name: string, action: () => Promise<unknown>, success?: string) {
    setBusy(name);
    setError(null);
    try {
      await action();
      await refreshAll();
      if (success) notify(success, "success");
    } catch (caught) {
      const message = caught instanceof ApiError ? caught.message : caught instanceof Error ? caught.message : "The action failed.";
      setError(message);
      notify(message, "danger");
    } finally {
      setBusy(null);
    }
  }

  async function ensurePreflight() {
    if (!project) return false;
    try {
      await api.projectPreflight(project.id);
      await refreshAll();
      notify("Provider and included usage checked.", "success");
      return true;
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : "Provider preflight failed.";
      setError(message);
      notify(message, "danger");
      return false;
    }
  }

  async function start() {
    if (!project) return;
    if (!snapshot.data?.preflight_fresh) {
      const ok = await ensurePreflight();
      if (!ok) return;
    }
    await act("start", () => api.startRun(project.id, newIdempotencyKey()), "Investigation started.");
  }

  async function resume() {
    if (!project) return;
    if (!snapshot.data?.preflight_fresh) {
      const ok = await ensurePreflight();
      if (!ok) return;
    }
    await act("resume", () => api.resume(project.id), "Resume requested.");
  }

  async function verify() {
    await act("verify", async () => {
      const result = await api.verify(projectId);
      setVerified(result);
    });
  }

  async function startFollowUp() {
    if (!followUp.trim() || !project) return;
    setBusy("followup");
    setError(null);
    try {
      const draft = await api.createDraft(followUp.trim(), {
        parent: project.id, preview_local: true,
        attachments:Object.entries(carry).map(([name,text])=>({name,text})),
      });
      window.sessionStorage.removeItem(`commons.followup.${project.id}`);
      navigate(`/new/${draft.id}`);
    } catch (caught) {
      window.sessionStorage.setItem(`commons.followup.${project.id}`,followUp);
      const message = caught instanceof Error ? caught.message : "The follow-up draft could not be created.";
      setError(message);
      notify(message, "danger");
    } finally {
      setBusy(null);
    }
  }

  function onTabKey(event: ReactKeyboardEvent, current: Tab) {
    const order: Tab[] = ["report", "activity", "evidence", "perspectives"];
    const index = order.indexOf(current);
    let next: Tab | null = null;
    if (event.key === "ArrowRight") next = order[(index + 1) % order.length];
    if (event.key === "ArrowLeft") next = order[(index - 1 + order.length) % order.length];
    if (event.key === "Home") next = order[0];
    if (event.key === "End") next = order[order.length - 1];
    if (next) {
      event.preventDefault();
      setTab(next);
      tabRefs.current[next]?.focus();
    }
  }

  if (snapshot.loading && !project) {
    return <div className="page"><Skeleton lines={8} /></div>;
  }
  if (snapshot.error || !project) {
    return (
      <div className="page page--narrow">
        <Callout tone="danger" title="This investigation could not be opened">
          {snapshot.error instanceof ApiError ? snapshot.error.message : "The record may have moved or been deleted."}
        </Callout>
        <Link to="/library" className="text-link"><ArrowLeft size={15} /> Back to library</Link>
      </div>
    );
  }

  return (
    <div className="page page--project">
      <p className="sr-only" role="status" aria-live="polite">{announcement}</p>
      <div className="project-head">
        <div className="project-head__top">
          <Link to="/library" className="text-link"><ArrowLeft size={15} aria-hidden="true" /> Library</Link>
          <div className="project-head__actions">
            <a className="button button--quiet button--sm" href={api.dossierUrl(project.id)} download>
              <FileText size={15} aria-hidden="true" /> Dossier
            </a>
            <a className="button button--quiet button--sm" href={api.replicationUrl(project.id)} download>
              <Download size={15} aria-hidden="true" /> Replication packet
            </a>
            <a className="button button--quiet button--sm" href={api.exportUrl(project.id)} download>
              <Download size={15} aria-hidden="true" /> Export archive
            </a>
            {!project.demo && !activeRun && ["ready"].includes(project.state) ? (
              <Button size="sm" onClick={start} busy={busy === "start"}>
                <Play size={15} aria-hidden="true" /> Start investigation
              </Button>
            ) : null}
            {!project.demo && !activeRun && ["paused", "blocked"].includes(project.state) ? (
              <Button size="sm" onClick={resume} busy={busy === "resume"}>
                <RefreshCw size={15} aria-hidden="true" /> Resume
              </Button>
            ) : null}
            {!project.demo && !activeRun && run?.state === "needs_reconciliation" ? (
              <Button variant="secondary" size="sm" busy={busy === "reconcile"}
                onClick={() => act("reconcile", () => api.reconcile(project.id), "Reconciliation checked.")}>
                <Wrench size={15} aria-hidden="true" /> Reconcile
              </Button>
            ) : null}
          </div>
        </div>
        <div className="project-head__title">
          <div>
            <div className="project-head__badges">
              <StateBadge state={state} demo={project.demo} />
              {visibleRound && (report.data?.rounds.length ?? 0) > 1 &&
                <span className="muted">Round {visibleRound.round}</span>}
              <EvidenceBadge disposition={visibleRound?.status || (project.profile === "exploratory" ? "exploratory" : "unqualified")}
                label={visibleRound?.status==="qualified" ? "Qualified · registered checks only" : undefined} />
              {project.parent ? <Link className="text-link"
                to={(project.parent.startsWith("local-")?"/local/":"/projects/")+encodeURIComponent(project.parent)}>Parent investigation</Link> : null}
            </div>
            <h1>{project.title}</h1>
            <p className="project-head__question">{project.question}</p>
          </div>
          <div className="project-head__metrics" aria-label="Run summary">
            <div><span>Elapsed</span><strong>{formatDuration(run?.started_at, run?.finished_at || undefined)}</strong></div>
            <div><span>Research steps</span><strong>{facts ? `${facts.turns_reserved}/${facts.turns_allowed}` : `${project.turns_reserved}/${project.allowance.turns}`}</strong></div>
            <div><span>Review rounds</span><strong>{project.counts.rounds}/{project.allowance.rounds}</strong></div>
          </div>
        </div>
        {activeRun && !project.demo && <div className="run-overview">
          <p role="status">
            {project.counts.accepted} accepted steps · {report.data?.sources.filter(s=>s.trusted).length ?? 0} admitted sources · {project.counts.contradicted} contradicted claims · {Math.max(0,project.allowance.turns-project.turns_reserved)} turns unreserved
          </p>
          <p className="muted">Pause to review the evidence or start a follow-up with a different question. A new draft has separate approval.</p>
          {tab!=="activity" && <div className="button-row">
            <Button variant="secondary" onClick={()=>{setTab("activity");tabRefs.current.activity?.focus()}}>See current activity</Button>
            {run?.state==="running" && <Button variant="secondary" disabled={!!busy} onClick={()=>act("pause",()=>api.pause(project.id),"Pause requested.")}>Pause after this step</Button>}
            {run?.state!=="stopping" && <Button variant="danger" disabled={!!busy} onClick={()=>act("stop",()=>api.stop(project.id),"Stop requested.")}>Stop investigation</Button>}
          </div>}
        </div>}
        {project.demo ? (
          <p className="banner banner--sample">
            Sample workspace — this record is simulated. No AI inference, provider dispatch or external
            evidence retrieval occurred. The checks below reproduce the local fixture only.
          </p>
        ) : null}
        {stream === "reconnecting" ? (
          <p className="banner banner--caution" role="status">
            <RefreshCw size={15} className="spin" aria-hidden="true" /> Live updates paused. Reconnecting;
            the durable ledger is unchanged.
          </p>
        ) : null}
        {error ? <Callout tone="danger" title="Action did not complete">{error}</Callout> : null}
        {project.state === "blocked" || run?.state === "blocked" ? (
          <Callout tone="danger" title="The investigation needs attention">
            {project.reason || run?.error || "The provider or a registered prerequisite rejected the next step."}
            {" "}No further work will start until this is resolved. Findings already recorded are preserved.
          </Callout>
        ) : null}
        {run?.state === "needs_reconciliation" ? (
          <Callout tone="caution" title="An external outcome is still uncertain">
            {run.error || "The provider did not confirm a safe stop or pause."} The reservation and any
            recorded result are retained; reconcile the attempt before starting or resuming.
          </Callout>
        ) : null}
      </div>

      <div className="tabs" role="tablist" aria-label="Investigation views">
        {([
          ["report", "Report", FileText],
          ["activity", "Activity", Timer],
          ["evidence", "Evidence", ShieldCheck],
          ["perspectives", "Perspectives", GitBranch],
        ] as const).map(([id, label, Icon]) => (
          <button
            key={id}
            ref={(element) => { tabRefs.current[id] = element; }}
            type="button"
            role="tab"
            id={`tab-${id}`}
            aria-selected={tab === id}
            aria-controls={`panel-${id}`}
            tabIndex={tab === id ? 0 : -1}
            className={`tab ${tab === id ? "tab--active" : ""}`}
            onClick={() => setTab(id)}
            onKeyDown={(event) => onTabKey(event, id)}
          >
            <Icon size={16} aria-hidden="true" /> {label}
            {id === "evidence" && report.data ? <span className="tab__count">{report.data.sources.length}</span> : null}
          </button>
        ))}
      </div>

      {(tab === "report" || tab === "evidence") && report.data && report.data.rounds.length > 1 ? (
        <div className="round-selector">
          <label htmlFor="round-select">Reviewing round</label>
          <select id="round-select" value={visibleRound?.round ?? ""}
            onChange={(event) => setSelectedRound(Number(event.target.value))}>
            {report.data.rounds.map((item) => (
              <option key={item.round} value={item.round}>
                Round {item.round} — {item.status}{item.exploratory ? " (exploratory)" : ""}
              </option>
            ))}
          </select>
        </div>
      ) : null}

      {tab === "report" ? (
        <section id="panel-report" role="tabpanel" aria-labelledby="tab-report" className="tab-panel">
          {report.loading ? <Skeleton lines={7} /> : null}
          {report.error ? (
            <Callout tone="danger" title="The report could not be loaded">{report.error.message}</Callout>
          ) : null}
          {report.data ? (
            <>
              <ReportView report={report.data} round={visibleRound} onInspectClaim={inspectClaim}
                onVerify={verify} verifying={busy === "verify"} verified={verified} />
            </>
          ) : null}
          {!report.loading && !report.data ? (
            <EmptyState title="No reviewed report yet">
              The agenda and recorded activity remain available. A report appears only after an accepted
              investigation and independent review.
            </EmptyState>
          ) : null}
          {!project.demo && !!report.data?.sources.length && <details className="branch">
            <summary>Choose source excerpts for a follow-up</summary>
            <p>Only selected text is copied. Review up to five excerpts of 6,000 characters each, 12,000 total.
              Each filename includes the digest of the original source. Edited excerpts get a new digest.
              You can remove the copy before starting a new investigation.</p>
            {report.data.sources.map(row=>{
              const name=row.id+"-"+row.sha256+".txt";
              return <div key={row.id}>
                {name in carry ? <>
                  <label>Review excerpt from {row.id}<textarea rows={5} value={carry[name]}
                    onChange={e=>setCarry({...carry,[name]:e.target.value})}/></label>
                  <button className="text-link" onClick={()=>{const next={...carry};delete next[name];setCarry(next)}}>Remove {row.id}</button>
                </> : <Button variant="quiet" disabled={!!busy || !row.sha256 || Object.keys(carry).length>=5}
                  onClick={()=>selectSource(row.id,row.sha256)}>Copy {row.id} for review</Button>}
              </div>;
            })}
          </details>}
          {!project.demo ? <FollowUp projectId={project.id} value={followUp} onChange={setFollowUp}
            onOpen={startFollowUp} busy={busy === "followup" || busy==="carry"} /> : null}
        </section>
      ) : null}

      {tab === "activity" ? (
        <section id="panel-activity" role="tabpanel" aria-labelledby="tab-activity" className="tab-panel">
          <ActivityView
            project={project} report={report.data} events={events} run={run} busy={busy}
            onPause={() => act("pause", () => api.pause(project.id), "Pause requested.")}
            onStop={() => act("stop", () => api.stop(project.id), "Stop requested.")}
            onResume={resume}
            onReconcile={() => act("reconcile", () => api.reconcile(project.id), "Reconciliation checked.")}
            onPreflight={async () => { await ensurePreflight(); }}
          />
        </section>
      ) : null}

      {tab === "evidence" ? (
        <section id="panel-evidence" role="tabpanel" aria-labelledby="tab-evidence" className="tab-panel">
          <div className="evidence-grid">
            <section className="report-section" aria-labelledby="sources-heading">
              <div className="section-head">
                <h2 id="sources-heading">Registered sources</h2>
                <span className="muted">{report.data?.sources.length || 0}</span>
              </div>
              {report.data?.sources.length ? (
                <ul className="source-list">
                  {report.data.sources.map((source) => (
                    <li key={source.id}>
                      <button type="button" className="source-row" onClick={() => inspectSource(source.id)}>
                        <div>
                          <strong>{source.id}</strong>
                          <span>{source.origin}</span>
                        </div>
                        <div className="source-row__meta">
                          <span className={`badge badge--${source.trusted ? "unknown" : "caution"}`}>
                            {source.trusted ? "Admitted" : "Unretrieved"}
                          </span>
                          <span>{source.byte_length} bytes</span>
                          <ArrowRight size={15} aria-hidden="true" />
                        </div>
                      </button>
                    </li>
                  ))}
                </ul>
              ) : <p className="muted">This exploratory project has no registered sources.</p>}
              <p className="field__help">
                Provenance labels are not truth labels. A source digest establishes identity; only a
                registered check establishes the scoped result.
              </p>
            </section>
            <section className="report-section" aria-labelledby="claim-ledger-heading">
              <div className="section-head">
                <h2 id="claim-ledger-heading">Claim ledger</h2>
                <span className="muted">{visibleRound?.claims.length || 0}</span>
              </div>
              {visibleRound?.claims.length ? (
                <div className="claim-list">
                  {visibleRound.claims.map((claim) => (
                    <button type="button" key={claim.id} className="claim-row" onClick={() => inspectClaim(claim)}>
                      <div>
                        <EvidenceBadge disposition={claim.disposition} />
                        <strong>{claim.claim?.statement || claim.id}</strong>
                        <span className="muted">Asserted: {String(claim.claim?.asserted ?? "—")}</span>
                      </div>
                      <ArrowRight size={15} aria-hidden="true" />
                    </button>
                  ))}
                </div>
              ) : <p className="muted">{visibleRound ? "No claims were recorded for this round." : "No claim ledger exists for this project yet."}</p>}
            </section>
          </div>
        </section>
      ) : null}

      {tab === "perspectives" ? (
        <section id="panel-perspectives" role="tabpanel" aria-labelledby="tab-perspectives" className="tab-panel">
          {report.data ? <PerspectivesView report={report.data} /> : <Skeleton lines={6} />}
        </section>
      ) : null}

      <EvidenceInspector
        open={inspector}
        onClose={() => setInspector(false)}
        projectId={project.id}
        report={report.data}
        claim={selectedClaim}
        sourceId={selectedSource}
      />
    </div>
  );
}

function FollowUp({
  projectId, value, onChange, onOpen, busy,
}: { projectId: string; value: string; onChange: (value: string) => void; onOpen: () => void; busy: boolean }) {
  return (
    <section className="follow-up" aria-labelledby="follow-up-heading">
      <div className="section-head">
        <h2 id="follow-up-heading">Ask a follow-up</h2>
        <span className="muted">Requires a new scope</span>
      </div>
      <p className="field__help">
        A follow-up preserves the parent project and starts a new, separately approved investigation.
        It never extends the current allowance or silently restarts work.
      </p>
      <Composer
        compact
        busy={busy}
        value={value}
        onChange={onChange}
        onSubmit={onOpen}
        submitLabel="Shape follow-up"
        storageKey={`commons.followup.${projectId}`}
        placeholder="What should this record investigate next?"
      />
    </section>
  );
}
