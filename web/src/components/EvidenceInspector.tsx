import { useEffect, useState } from "react";
import { ShieldCheck } from "lucide-react";
import { api } from "../api";

import { reasonLabel } from "../labels";
import type { Claim, Report, SourceSummary } from "../types";
import { Dialog } from "./Dialog";
import { EmptyState, EvidenceBadge, Skeleton } from "./ui";

export function EvidenceInspector({
  open, onClose, projectId, report, claim, sourceId,
}: {
  open: boolean;
  onClose: () => void;
  projectId: string;
  report: Report | null;
  claim: Claim | null;
  sourceId: string | null;
}) {
  const [source, setSource] = useState<Record<string, unknown> | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const activeSource = sourceId || (claim?.claim?.source ?? null);

  useEffect(() => {
    if (!open || !activeSource) {
      setSource(null);
      return;
    }
    let cancelled = false;
    setSource(null);
    setLoading(true);
    setError(null);
    api.source(projectId, activeSource)
      .then((value) => {
        if (!cancelled) setSource(value);
      })
      .catch((caught) => {
        if (!cancelled) setError(caught instanceof Error ? caught.message : "The source could not be loaded.");
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [open, projectId, activeSource]);

  const summary: SourceSummary | undefined = report?.sources.find((item) => item.id === activeSource);
  const origin = typeof source?.origin === "string" ? source.origin : summary?.origin;

  const receipt = claim?.receipt;
  const quoteSpan = receipt?.review_quote_span as { quote?: string; start?: number; end?: number } | null | undefined;
  const negative = receipt?.negative_control;

  return (
    <Dialog open={open} onClose={onClose} title={claim ? "Claim and evidence" : "Source inspector"} className="dialog--inspector">
      {claim ? (
        <div className="inspector-claim">
          <div className="inspector-claim__head">
            <EvidenceBadge disposition={claim.disposition} />
            <span className="muted">{claim.required ? "Registered claim" : "Unregistered assertion"}</span>
          </div>
          <h3>{claim.claim?.statement || "No assertion was recorded"}</h3>
          <dl className="meta-grid">
            <div><dt>Asserted value</dt><dd>{String(claim.claim?.asserted ?? "—")}</dd></div>
            <div><dt>Disposition</dt><dd>{claim.disposition}</dd></div>
            <div><dt>Reason</dt><dd>{reasonLabel(claim.reason) || "—"}</dd></div>
            <div><dt>Source</dt><dd>{claim.claim?.source || activeSource || "—"}</dd></div>
          </dl>
          {claim.review ? (
            <section className="inspector-section">
              <h4>Independent review</h4>
              <blockquote>{claim.review.quote || "No exact quote was recorded."}</blockquote>
              <p>{claim.review.rationale}</p>
              <p className="muted">Disposition recorded by the reviewer: {claim.review.disposition}</p>
            </section>
          ) : (
            <p className="muted">No review was recorded for this claim.</p>
          )}
          {receipt ? (
            <section className="inspector-section">
              <h4>Verification receipt</h4>
              <dl className="meta-grid">
                <div><dt>Check</dt><dd>{String((receipt.method as Record<string, unknown>)?.kind || "—")}</dd></div>
                <div><dt>Outcome</dt><dd>{receipt.outcome || "—"}</dd></div>
                <div><dt>Negative control</dt><dd>{negative ? `${String(negative.asserted)} → ${negative.outcome}` : "—"}</dd></div>
                <div><dt>Receipt schema</dt><dd>{receipt.schema}</dd></div>
              </dl>
              {negative?.scope && <p>Control scope · {negative.scope.replaceAll("_"," ")}</p>}
              {receipt.check_scope && <p>Checked · {receipt.check_scope.replaceAll("_"," ")}</p>}
              {receipt.lineage && <p>Source independence · {receipt.lineage.status}. {receipt.lineage.basis}</p>}
              {receipt.passages && <details><summary>Passage context and source identities</summary>
                <pre tabIndex={0}>{JSON.stringify(receipt.passages,null,2)}</pre></details>}
              <p>A separate review assignment may use the same model and see the proposed answer.</p>
              {quoteSpan?.quote ? (
                <div className="quote-span">
                  <span className="muted">Registered review quote</span>
                  <blockquote>{quoteSpan.quote}</blockquote>
                </div>
              ) : null}
              <p className="field__help">
                A matching check establishes only the registered scope. It is not a truth score or a
                claim about the rest of the report.
              </p>
            </section>
          ) : null}
        </div>
      ) : null}

      <section className="inspector-source" aria-labelledby="source-heading">
        <div className="section-head">
          <h3 id="source-heading">Registered source</h3>
          {summary ? <span className="badge badge--unknown">{summary.trusted ? "Admitted" : "Unretrieved"}</span> : null}
        </div>
        {loading ? <Skeleton lines={4} /> : null}
        {error ? <p className="field-error" role="alert">{error}</p> : null}
        {!loading && !activeSource ? <EmptyState title="No source selected">Choose a claim or source to inspect.</EmptyState> : null}
        {source && !loading ? (
          <>
            <dl className="meta-grid">
              <div><dt>Origin</dt><dd>{origin || "—"}</dd></div>
              <div><dt>Origin status</dt><dd>{String(source.origin_status || "—")}</dd></div>
              <div><dt>Retrieval</dt><dd>{String(source.status || "—")}</dd></div>
              <div><dt>SHA-256</dt><dd className="mono">{String(source.sha256 || "—")}</dd></div>
              <div><dt>Bytes</dt><dd>{String(source.byte_length ?? "—")}</dd></div>
              <div><dt>Attempts</dt><dd>{Array.isArray(source.attempts) ? source.attempts.length : 0}</dd></div>
            </dl>
            <div className="source-text">
              <div className="source-text__head">
                <span><ShieldCheck size={15} aria-hidden="true" /> Retained source text</span>
                <span className="muted">Untrusted data</span>
              </div>
              <pre tabIndex={0}>{String(source.text || "No text was retained.")}</pre>
              {source.truncated ? <p className="field__help">Display truncated; the full bounded record remains local.</p> : null}
            </div>
            <p className="field__help">
              A retrieved URL is not automatically verified evidence. The digest establishes byte identity;
              the check establishes only the registered scope.
            </p>
          </>
        ) : null}
      </section>
    </Dialog>
  );
}
