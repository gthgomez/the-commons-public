import {
  AlertTriangle, BadgeCheck, CheckCircle2, CircleDashed, FileText,
  FlaskConical, GitBranch, Quote, ShieldQuestion, XCircle,
} from "lucide-react";
import type { Claim, Report, Round, PacketCheck } from "../types";
import { reasonLabel } from "../labels";
import { Prose } from "./Prose";
import { Callout, EmptyState, EvidenceBadge } from "./ui";

export function ReportView({
  round, onInspectClaim, onVerify, verifying, verified,
}: {
  report: Report;
  round: Round | null;
  onInspectClaim: (claim: Claim) => void;
  onVerify: () => void;
  verifying: boolean;
  verified: { qualification_receipts_reproduced: number; checked_at: string } | null;
}) {
  const latest = round;
  if (!latest) {
    return (
      <EmptyState title="No report yet">
        The investigation has not produced a reviewed round. Recorded activity remains available in the
        Activity tab; nothing is inferred from an empty state.
      </EmptyState>
    );
  }
  const investigation = latest.investigation;
  return (
    <div className="report">
      <ReportStatus round={latest} onVerify={onVerify} verifying={verifying} verified={verified} />

      {!investigation ? (
        <Callout tone="caution" title="The report could not be read">
          The qualification receipt exists, but the retained investigation output is unavailable. The raw
          attempt and receipt remain in the ledger.
        </Callout>
      ) : (
        <>
          <section className="report-section" aria-labelledby="findings-heading">
            <h2 id="findings-heading">Findings</h2>
            <p className="muted">{latest.exploratory ? "Exploratory interpretation" : "Investigator interpretation"} · {latest.claims.filter(c=>c.receipt).length} claim receipts. Checks cover only the named claims.</p>
            {latest.packet_size ? <CitedAnswer text={investigation.report} checks={latest.packet_checks || []}/>
              : <Prose text={investigation.report} />}
            <div className="claim-links">
              {latest.claims.map((claim,index)=>claim.claim?.source && <button
                key={claim.id} className="button button--secondary button--sm"
                onClick={()=>onInspectClaim(claim)}>
                [{index+1}] {claim.claim.source} · {claim.disposition}
              </button>)}
            </div>
          </section>

          <section className="report-section" aria-labelledby="claims-heading">
            <div className="section-head">
              <h2 id="claims-heading">Claims and evidence</h2>
              <span className="muted">{latest.claims.length} recorded</span>
            </div>
            {latest.claims.length === 0 ? (
              <p className="muted">No claims were registered for this exploratory round.</p>
            ) : (
              <div className="claim-list">
                {latest.claims.map((claim) => (
                  <ClaimCard key={claim.id} claim={claim} onInspect={() => onInspectClaim(claim)} />
                ))}
              </div>
            )}
          </section>

          <div className="report-split">
            <section className="report-section" aria-labelledby="limits-heading">
              <h2 id="limits-heading"><ShieldQuestion size={19} aria-hidden="true" /> Limitations</h2>
              <Prose text={investigation.limitations} />
            </section>
            <section className="report-section" aria-labelledby="negative-heading">
              <h2 id="negative-heading"><AlertTriangle size={19} aria-hidden="true" /> Negative results</h2>
              <Prose text={investigation.negative_results} />
            </section>
          </div>

          <section className="report-section" aria-labelledby="alternatives-heading">
            <h2 id="alternatives-heading"><GitBranch size={19} aria-hidden="true" /> Alternative explanations</h2>
            <Prose text={investigation.alternatives} />
          </section>
        </>
      )}

      <ReviewSection round={latest} />

      {latest.follow_up ? (
        <section className="report-section follow-up-card" aria-labelledby="followup-heading">
          <div className="section-head">
            <h2 id="followup-heading">Proposed next question</h2>
            <EvidenceBadge disposition="unresolved"
              label={latest.follow_up_scheduled ? "Scheduled within allowance" : "Not scheduled"} />
          </div>
          <h3>{latest.follow_up.question}</h3>
          <p>What would change the conclusion? Compare the prediction with a new observation. This proposal alone provides no evidence.</p>
          {latest.design_review && <details><summary>Design review · {latest.design_review.replaceAll("_"," ")}</summary>
            <pre>{JSON.stringify(latest.follow_up,null,2)}</pre></details>}
          <dl className="meta-grid">
            <div><dt>Prediction</dt><dd>{latest.follow_up.prediction}</dd></div>
            <div><dt>Experiment</dt><dd>{latest.follow_up.experiment}</dd></div>
            <div><dt>Why it matters</dt><dd>{latest.follow_up.reason}</dd></div>
          </dl>
          <p className="field__help">
            A follow-up is not started by viewing it. Continue with the follow-up composer below; it
            creates a new project with a fresh scope, preflight and approval.
          </p>
        </section>
      ) : null}

      <section className="report-section" aria-labelledby="receipts-heading">
        <div className="section-head">
          <h2 id="receipts-heading"><BadgeCheck size={19} aria-hidden="true" /> Receipts</h2>
          <span className="muted">Round {latest.round} · Receipts recorded {latest.claims.filter(c=>c.receipt).length}</span>
        </div>
        <p>
          {latest.exploratory
            ? "This round was exploratory; there are no registered claim receipts."
            : latest.status === "qualified"
              ? "Each registered check matched and a separate reviewer supplied a quote. Other statements remain unchecked."
              : "At least one registered claim is unresolved, contradicted or missing a review quote."}
        </p>
        {verified ? (
          <Callout tone={verified.qualification_receipts_reproduced > 0 ? "success" : "caution"}
            title={`${verified.qualification_receipts_reproduced} receipt(s) reproduced from the local record`}>
            Across all recorded rounds. Recomputed at {new Date(verified.checked_at).toLocaleString()}. This establishes internal
            consistency, not external truth.
          </Callout>
        ) : null}
        <p className="field__help">
          Completion is not scientific truth. A qualified label applies only to the registered claim scope.
        </p>
      </section>
    </div>
  );
}

function ReportStatus({
  round, onVerify, verifying, verified,
}: {
  round: Round;
  onVerify: () => void;
  verifying: boolean;
  verified: { qualification_receipts_reproduced: number; checked_at: string } | null;
}) {
  const tone = round.status === "blocked" ? "danger"
    : round.exploratory ? "unknown"
      : round.status === "qualified" ? "supported" : "caution";
  const label = round.status === "blocked" ? "Blocked — review required"
    : round.exploratory ? "Exploratory — unverified"
      : round.status === "qualified" ? "Qualified within the registered scope"
        : "Unverified";
  const explanation = round.status === "blocked"
    ? "A reviewer recorded a material validity failure or a registered claim was contradicted. Read the review before relying on any conclusion."
    : round.exploratory
      ? "No claim checks were preregistered. The report is a research record, not verified evidence."
      : round.status === "qualified"
        ? "The registered checks matched and a reviewer quoted the supplied text. This does not establish broader meaning, independent observations or the accuracy of other claims."
        : "At least one registered claim remains unresolved, contradicted or insufficiently supported.";
  return (
    <div className={`report-status report-status--${tone}`} role="status">
      <div className="report-status__icon">
        {tone === "supported" ? <CheckCircle2 size={22} aria-hidden="true" />
          : tone === "danger" ? <XCircle size={22} aria-hidden="true" />
            : <CircleDashed size={22} aria-hidden="true" />}
      </div>
      <div>
        <strong>{label}</strong>
        <p>{explanation}</p>
        <div className="report-status__meta">
          <span>Round {round.round}</span>
          <span>{round.independent_review ? "Independent review recorded" : "No independent review"}</span>
          <span>{round.claims.length} claim{round.claims.length === 1 ? "" : "s"}</span>
        </div>
      </div>
      <button type="button" className="button button--quiet button--sm" onClick={onVerify} disabled={verifying}>
        {verifying ? "Reproducing…" : verified ? "Reproduce again" : "Reproduce receipts"}
      </button>
    </div>
  );
}

function ClaimCard({ claim, onInspect }: { claim: Claim; onInspect: () => void }) {
  const statement = claim.claim?.statement || "No registered assertion";
  return (
    <article className="claim-card">
      <div className="claim-card__body">
        <div className="claim-card__head">
          <EvidenceBadge disposition={claim.disposition} />
          {claim.required ? <span className="tag">Registered</span> : <span className="tag tag--muted">Unregistered</span>}
        </div>
        <h3>{statement}</h3>
        <p className="claim-card__value">Asserted: <strong>{String(claim.claim?.asserted ?? "—")}</strong></p>
        {claim.review?.quote ? (
          <blockquote className="claim-card__quote"><Quote size={14} aria-hidden="true" /> {claim.review.quote}</blockquote>
        ) : null}
        {claim.reason ? <p className="muted">{reasonLabel(claim.reason)}</p> : null}
      </div>
      <button type="button" className="button button--secondary button--sm" onClick={onInspect}>
        Inspect evidence
      </button>
    </article>
  );
}

function ReviewSection({ round }: { round: Round }) {
  const review = round.review;
  if (!review) {
    return (
      <section className="report-section" aria-labelledby="review-heading">
        <h2 id="review-heading"><FileText size={19} aria-hidden="true" /> Independent review</h2>
        <p className="muted">No accepted review is recorded for this round.</p>
      </section>
    );
  }
  return (
    <section className="report-section review-section" aria-labelledby="review-heading">
      <div className="section-head">
        <h2 id="review-heading"><FlaskConical size={19} aria-hidden="true" /> Independent review</h2>
        <span className="muted">Separate assignment · the reviewer sees the report and may use the same model</span>
      </div>
      {round.severe_failures.length > 0 ? (
        <Callout tone="danger" title="Material validity objections">
          <ul>
            {round.severe_failures.map((failure, index) => (
              <li key={index}><strong>{failure.category}</strong> — {failure.rationale}</li>
            ))}
          </ul>
        </Callout>
      ) : (
        <p className="muted">No severe validity failure was recorded.</p>
      )}
      <div className="review-claims">
        {review.claims.map((item) => (
          <div key={item.id} className="review-claim">
            <div className="section-head">
              <h3>{item.id}</h3>
              <EvidenceBadge disposition={item.disposition} />
            </div>
            {item.quote ? <blockquote>{item.quote}</blockquote> : null}
            <p>{item.rationale}</p>
          </div>
        ))}
      </div>
      {review.claims.length === 0 ? <p className="muted">The reviewer recorded no claim dispositions.</p> : null}
    </section>
  );
}

function CitedAnswer({text,checks}:{text:string;checks:PacketCheck[]}) {
  const refs=checks.map((check,index)=>({check,index,at:text.indexOf(check.claim)+check.claim.length}))
    .filter(({check})=>check.span && text.includes(check.claim))
    .sort((a,b)=>a.at-b.at);
  return <>
    {refs.length ? <div className="prose"><p style={{whiteSpace:"pre-wrap"}}>
      {refs.map(({at,index},i)=><span key={index}>
        {text.slice(i?refs[i-1].at:0,at)}<a className="text-link" href={"#packet-"+index}
          aria-label={"Read passage "+(index+1)}> [{index+1}]</a>
      </span>)}
      {text.slice(refs[refs.length-1].at)}
    </p></div> : <Prose text={text}/>}
    <h3>Supplied material</h3>
    <p>{refs.length} of {checks.length} citations located. Only the words and their location were checked.
      Uncited statements and the interpretation remain unchecked.</p>
    {checks.map((c,i)=><section className="passage" tabIndex={-1} id={"packet-"+i} key={i}>
      <strong>[{i+1}] {c.source} · {c.status.replaceAll("_"," ")}</strong>
      <p>{c.claim}</p>
      {c.span ? <>
        <blockquote>{c.before}<mark>{c.quote}</mark>{c.after}</blockquote>
        <small>{c.name} · UTF-8 bytes {c.span.start_byte}–{c.span.end_byte} (end excluded)</small>
        <details><summary>Source SHA-256</summary><code>{c.digest}</code></details>
      </> : <p>Unconfirmed quotation from the model · {c.quote}</p>}
    </section>)}
  </>;
}
