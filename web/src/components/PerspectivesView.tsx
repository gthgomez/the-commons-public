import { Link } from "react-router-dom";
import { ArrowRight, GitBranch, Users } from "lucide-react";
import type { Report } from "../types";
import { Prose } from "./Prose";
import { EmptyState, EvidenceBadge } from "./ui";

export function PerspectivesView({ report }: { report: Report }) {
  const agenda = report.perspectives.agenda;
  return (
    <div className="perspectives">
      <section className="report-section" aria-labelledby="agenda-heading">
        <div className="section-head">
          <h2 id="agenda-heading"><GitBranch size={19} aria-hidden="true" /> Research agenda</h2>
          <span className="muted">First independent worker</span>
        </div>
        {agenda ? (
          <>
            <h3>{agenda.question}</h3>
            <p><strong>Objective.</strong> {agenda.objective}</p>
            <p><strong>Discriminating experiment.</strong> {agenda.experiment}</p>
            <div className="hypothesis-grid">
              {agenda.hypotheses.map((item, index) => (
                <div key={index} className="hypothesis">
                  <span className="tag">Hypothesis {index + 1}</span>
                  <h4>{item.hypothesis}</h4>
                  <p><strong>Prediction.</strong> {item.prediction}</p>
                </div>
              ))}
            </div>
            {agenda.fallback ? <p className="field__help"><strong>Independent fallback.</strong> {agenda.fallback}</p> : null}
          </>
        ) : (
          <EmptyState title="No agenda recorded">The first worker has not produced an accepted agenda.</EmptyState>
        )}
      </section>

      {report.perspectives.rounds.map((round) => (
        <section key={round.round} className="perspective-round" aria-labelledby={`round-${round.round}`}>
          <div className="section-head">
            <h2 id={`round-${round.round}`}>Round {round.round}</h2>
            <EvidenceBadge disposition={round.status} />
          </div>
          <div className="perspective-pair">
            <article className="perspective-card">
              <div className="section-head">
                <h3>Investigator</h3>
                <span className="badge badge--unknown">Agent report</span>
              </div>
              {round.investigation ? (
                <>
                  <Prose text={round.investigation.report} />
                  <details>
                    <summary>Limitations and negative results</summary>
                    <Prose text={round.investigation.limitations} />
                    <Prose text={round.investigation.negative_results} />
                  </details>
                </>
              ) : <p className="muted">No accepted investigation output.</p>}
            </article>
            <article className="perspective-card">
              <div className="section-head">
                <h3>Independent reviewer</h3>
                <span className="badge badge--unknown">Separate worker</span>
              </div>
              {round.review ? (
                <>
                  {round.review.claims.map((claim) => (
                    <div key={claim.id} className="review-claim">
                      <div className="section-head">
                        <h4>{claim.id}</h4>
                        <EvidenceBadge disposition={claim.disposition} />
                      </div>
                      <blockquote>{claim.quote}</blockquote>
                      <p>{claim.rationale}</p>
                    </div>
                  ))}
                  {round.review.severe_failures.length > 0 ? (
                    <div className="severe-list">
                      <h4>Material validity objections</h4>
                      <ul>
                        {round.review.severe_failures.map((failure, index) => (
                          <li key={index}><strong>{failure.category}</strong> — {failure.rationale}</li>
                        ))}
                      </ul>
                    </div>
                  ) : <p className="muted">No severe validity failure recorded.</p>}
                </>
              ) : <p className="muted">No accepted review output.</p>}
            </article>
          </div>
        </section>
      ))}

      <section className="report-section collective-teaser" aria-labelledby="collective-teaser">
        <div className="section-head">
          <h2 id="collective-teaser"><Users size={19} aria-hidden="true" /> Collective perspectives</h2>
          <span className="badge badge--demo">Experimental</span>
        </div>
        <p>
          The collective experiment records independent proposals, rotating critique and preserved
          dissent. It is opt-in and separate from this solo-plus-review project.
        </p>
        <Link className="text-link" to="/collective">
          Inspect the archived sample <ArrowRight size={15} aria-hidden="true" />
        </Link>
      </section>
    </div>
  );
}
