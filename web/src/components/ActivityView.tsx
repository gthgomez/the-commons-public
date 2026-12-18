import { useMemo } from "react";
import {
  AlertTriangle, CircleStop, Pause, Play, RefreshCw, ShieldCheck, Timer, Wrench,
} from "lucide-react";
import type { LedgerEvent, ProjectSummary, Report, RunRecord } from "../types";
import { classNames, formatDate, formatDuration } from "../format";
import { Button, StateBadge } from "./ui";

const MILESTONES = new Set([
  "accepted", "qualification_recorded", "project_completed", "project_blocked",
  "project_paused", "project_stopped", "unknown_outcome",
]);

function stepLabel(value: string) {
  const investigation = /^investigate-(\d+)$/.exec(value);
  if (investigation) return `Investigation ${investigation[1]}`;
  const review = /^review-(\d+)$/.exec(value);
  if (review) return `Independent review ${review[1]}`;
  if (value === "agenda") return "Research agenda";
  return value.replaceAll("_", " ");
}

function humanize(action: string) {
  const map: Record<string, string> = {
    project_registered: "Project registered",
    source_recorded: "Evidence source recorded",
    assignment_scheduled: "Research step scheduled",
    issued: "Worker turn reserved",
    thread_created: "Provider thread opened",
    turn_start_fenced: "Dispatch fence committed",
    turn_running: "Worker turn running",
    accepted: "Result accepted",
    failed: "Attempt failed",
    unknown_outcome: "Outcome uncertain — reconciliation required",
    qualification_recorded: "Independent review recorded",
    project_ready: "Project ready",
    project_completed: "Project completed",
    project_paused: "Project paused",
    project_stopped: "Project stopped",
    project_blocked: "Project blocked",
    project_exhausted: "Allowance exhausted",
  };
  return map[action] || action.replaceAll("_", " ");
}

export function ActivityView({
  project, report, events, run, busy, onPause, onStop, onResume, onReconcile, onPreflight,
}: {
  project: ProjectSummary;
  report: Report | null;
  events: LedgerEvent[];
  run: RunRecord | null;
  busy: string | null;
  onPause: () => void;
  onStop: () => void;
  onResume: () => void;
  onReconcile: () => void;
  onPreflight: () => void;
}) {
  const accounting = report?.accounting;
  const latest = events[events.length - 1];
  const milestone = useMemo(() => {
    for (let index = events.length - 1; index >= 0; index -= 1) {
      if (MILESTONES.has(events[index].action)) return events[index];
    }
    return null;
  }, [events]);
  const active = run && ["launching", "running", "pausing", "stopping"].includes(run.state);
  const reconciling = run && ["needs_reconciliation"].includes(run.state);
  const notification = milestone
    ? `${humanize(milestone.action)}${milestone.assignment ? `: ${stepLabel(milestone.assignment)}` : ""}`
    : "";

  return (
    <div className="activity">
      <p className="sr-only" role="status" aria-live="polite">{notification}</p>
      <div className="activity-grid">
        <section className="activity-feed" aria-labelledby="activity-heading">
          <div className="section-head">
            <h2 id="activity-heading">Recorded activity</h2>
            <span className="muted">{events.length} event{events.length === 1 ? "" : "s"} shown</span>
          </div>
          {project.demo ? (
            <p className="banner banner--sample">Sample workspace: every event below is simulated. No provider was called.</p>
          ) : null}
          {events.length === 0 ? (
            <p className="muted">No durable events have been recorded yet.</p>
          ) : (
            <ol className="timeline">
              {events.map((event) => (
                <li key={event.seq} className={classNames("timeline__item", MILESTONES.has(event.action) && "timeline__item--major")}>
                  <span className="timeline__dot" aria-hidden="true" />
                  <div className="timeline__body">
                    <div className="timeline__head">
                      <strong>{humanize(event.action)}</strong>
                      <time dateTime={event.at}>{formatDate(event.at)}</time>
                    </div>
                    <div className="timeline__meta">
                      {event.assignment ? <span>{stepLabel(event.assignment)}</span> : null}
                      {event.ticket ? <span className="mono">{event.ticket.slice(0, 10)}</span> : null}
                      <span>#{event.seq}</span>
                    </div>
                  </div>
                </li>
              ))}
            </ol>
          )}
          {events.length >= 500 ? <p className="field__help">Showing the most recent 500 events to keep rendering bounded.</p> : null}
        </section>

        <aside className="activity-aside" aria-label="Run controls and resources">
          <div className="summary-card">
            <div className="section-head">
              <h2>Current run</h2>
              <StateBadge state={run?.state || project.state} demo={project.demo} />
            </div>
            {run ? (
              <dl className="meta-grid meta-grid--single">
                <div><dt>Run</dt><dd className="mono">{run.id}</dd></div>
                <div><dt>Worker</dt><dd>{run.worker === "demo" ? "Offline sample worker" : "Codex app-server"}</dd></div>
                <div><dt>Elapsed</dt><dd><Timer size={13} aria-hidden="true" /> {formatDuration(run.started_at, run.finished_at || undefined)}</dd></div>
                <div><dt>Last update</dt><dd>{formatDate(run.updated_at)}</dd></div>
                <div><dt>Last engine result</dt><dd>{run.last_result || "—"}</dd></div>
              </dl>
            ) : (
              <p className="muted">No run has been registered for this project.</p>
            )}
            {run?.error ? <p className="field-error" role="alert">{run.error}</p> : null}
            {run?.state === "pausing" ? (
              <p className="pending-note">Pause requested. New work is blocked; the active provider step is being reconciled. The state changes only when it settles.</p>
            ) : null}
            {run?.state === "stopping" ? (
              <p className="pending-note">Stop requested. New work is blocked; the active step is being cancelled or its uncertain outcome retained.</p>
            ) : null}
            <div className="button-stack">
              {active && run?.state === "running" ? (
                <Button variant="secondary" size="sm" onClick={onPause} busy={busy === "pause"}>
                  <Pause size={15} aria-hidden="true" /> Pause after the current step
                </Button>
              ) : null}
              {active ? (
                <Button variant="danger" size="sm" onClick={onStop} busy={busy === "stop"}>
                  <CircleStop size={15} aria-hidden="true" /> Stop investigation
                </Button>
              ) : null}
              {!active && !project.demo && ["paused", "blocked"].includes(project.state) ? (
                <>
                  <Button size="sm" onClick={onResume} busy={busy === "resume"}>
                    <Play size={15} aria-hidden="true" /> Resume
                  </Button>
                  <Button variant="secondary" size="sm" onClick={onPreflight} busy={busy === "preflight"}>
                    <ShieldCheck size={15} aria-hidden="true" /> Check provider
                  </Button>
                </>
              ) : null}
              {!active && !project.demo && reconciling ? (
                <Button variant="secondary" size="sm" onClick={onReconcile} busy={busy === "reconcile"}>
                  <Wrench size={15} aria-hidden="true" /> Reconcile attempts
                </Button>
              ) : null}
            </div>
            <p className="field__help">
              Closing the browser does not cancel a run. The local host remains the execution authority.
            </p>
          </div>

          <div className="summary-card">
            <div className="section-head">
              <h2>Resources</h2>
              <span className="muted">From the ledger</span>
            </div>
            {accounting ? (
              <>
                <div className="resource">
                  <div className="resource__head">
                    <span>Worker turns reserved</span>
                    <strong>{accounting.turns_reserved} / {accounting.turns_allowed}</strong>
                  </div>
                  <div className="meter" role="progressbar" aria-label="Worker turns reserved"
                    aria-valuemin={0} aria-valuemax={accounting.turns_allowed} aria-valuenow={accounting.turns_reserved}>
                    <span style={{ width: `${Math.min(100, (accounting.turns_reserved / Math.max(1, accounting.turns_allowed)) * 100)}%` }} />
                  </div>
                  <p className="field__help">A reservation counts even if the attempt fails or its external outcome is unknown. This is not a dollar budget.</p>
                </div>
                <dl className="meta-grid meta-grid--single">
                  <div><dt>Reviewed rounds</dt><dd>{accounting.rounds_recorded} / {accounting.rounds_allowed}</dd></div>
                  <div><dt>Attempts</dt><dd>{accounting.accepted} accepted · {accounting.failed} failed</dd></div>
                  <div><dt>All turns including planning</dt><dd>{accounting.total.charges} reserved · {accounting.total.unresolved} uncertain</dd></div>
                  {Object.entries(accounting.stages).map(([stage,item])=>
                    <div key={stage}><dt>{stage}</dt><dd>{item.charges} reserved · {item.missing_usage} missing token counts</dd></div>)}
                  <div><dt>Source requests</dt><dd>{accounting.source_requests.attempts} · {accounting.source_requests.unresolved} uncertain</dd></div>
                  <div><dt>Tokens across all turns</dt><dd>{accounting.total.input_tokens ?? "Unknown"} in / {accounting.total.output_tokens ?? "Unknown"} out</dd></div>
                  <div><dt>Turn cost</dt><dd>{accounting.total.cost===null ? "Unknown / not reported" : "$"+accounting.total.cost.toFixed(6)}</dd></div>
                </dl>
              </>
            ) : <p className="muted">Accounting is unavailable until the project record loads.</p>}
          </div>

          {latest ? (
            <p className="activity-aside__latest">
              <RefreshCw size={14} aria-hidden="true" /> Last event {formatDate(latest.at)}
            </p>
          ) : null}
        </aside>
      </div>

      <section className="attempts" aria-labelledby="attempts-heading">
        <div className="section-head">
          <h2 id="attempts-heading">Attempts</h2>
          <span className="muted">Durable reservations</span>
        </div>
        {report && report.attempts.length > 0 ? (
          <div className="table-wrap">
            <table>
              <caption className="sr-only">Durable worker attempts and their recorded state</caption>
              <thead>
                <tr>
                  <th scope="col">Assignment</th>
                  <th scope="col">Ledger state</th>
                  <th scope="col">Execution phase</th>
                  <th scope="col">Started</th>
                  <th scope="col">Finished</th>
                  <th scope="col">Output digest</th>
                </tr>
              </thead>
              <tbody>
                {report.attempts.map((attempt) => (
                  <tr key={attempt.ticket}>
                    <th scope="row">{attempt.assignment}</th>
                    <td>{attempt.state}{attempt.failure ? ` · ${attempt.failure}` : ""}</td>
                    <td>{attempt.phase || "—"}</td>
                    <td>{formatDate(attempt.started_at)}</td>
                    <td>{attempt.finished_at ? formatDate(attempt.finished_at) : "—"}</td>
                    <td className="mono">{attempt.output_sha256 ? attempt.output_sha256.slice(0, 12) : "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="muted">No attempts have been reserved. Preflight and approval do not create one.</p>
        )}
      </section>

      {project.state === "blocked" ? (
        <p className="field-error" role="alert"><AlertTriangle size={15} aria-hidden="true" /> {project.reason || "The project is blocked and needs attention."}</p>
      ) : null}
    </div>
  );
}
