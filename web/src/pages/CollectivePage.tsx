import { useMemo, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import {
  ArrowRight, FlaskConical, Info, LockKeyhole, Plus, Users,
} from "lucide-react";
import { api, ApiError } from "../api";
import { useAsync, useDocumentTitle } from "../hooks";
import { relativeTime, truncate } from "../format";
import { Callout, EmptyState, Skeleton, StateBadge } from "../components/ui";
import { useToast } from "../components/Toast";
import type { CollectivePayload } from "../types";

const kindLabel: Record<string, string> = {
  proposal: "Independent proposal",
  critique: "Peer critique",
  finding: "Investigation",
};

type Artifact = NonNullable<CollectivePayload["artifacts"]>[number];

export function CollectivePage() {
  useDocumentTitle("Collective experiment");
  const navigate = useNavigate();
  const { notify } = useToast();
  const overview = useAsync(() => api.collective(), []);
  const [question, setQuestion] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [showSample, setShowSample] = useState(false);
  const grouped = useMemo(() => {
    const groups: Record<string, Artifact[]> = { proposal: [], critique: [], finding: [] };
    for (const artifact of overview.data?.sample?.artifacts || []) {
      (groups[artifact.kind] ||= []).push(artifact);
    }
    return groups;
  }, [overview.data]);

  async function create() {
    if (!question.trim()) {
      setError("Enter a collective research question first.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const inquiry = await api.createCollective({ question: question.trim() });
      navigate(`/collective/${inquiry.id}`);
    } catch (caught) {
      const message = caught instanceof ApiError ? caught.message : "The collective inquiry could not be created.";
      setError(message);
      notify(message, "danger");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="page">
      <header className="page-head">
        <div>
          <p className="eyebrow"><Users size={14} aria-hidden="true" /> Experimental</p>
          <h1>The collective</h1>
          <p className="page-head__lede">
            Equal-status researchers propose independently, critique one another and preserve dissent.
            This is an experiment, not a claim that a collective is superior to a strong solo investigator.
          </p>
        </div>
        <span className="badge badge--demo"><FlaskConical size={14} aria-hidden="true" /> Opt-in experiment</span>
      </header>

      {error ? <Callout tone="danger" title="Something needs attention">{error}</Callout> : null}
      {overview.data?.sample_error ? (
        <Callout tone="caution" title="The archived sample is unavailable">
          {overview.data.sample_error} The live collective inquiry workspace is unaffected.
        </Callout>
      ) : null}

      <div className="collective-layout">
        <div className="collective-main">
          <section className="panel" aria-labelledby="new-collective-heading">
            <div className="panel__head">
              <h2 id="new-collective-heading"><Plus size={18} aria-hidden="true" /> Start a collective inquiry</h2>
              <span className="muted">Review before running</span>
            </div>
            <p className="panel__lede">
              Ask an ordinary question. The next screen lets you review the participants, the protocol
              charter, the hard call limit and the provider before anything runs.
            </p>
            <label className="field">
              <span className="field__label">Collective research question</span>
              <textarea
                rows={3}
                maxLength={4000}
                value={question}
                onChange={(event) => setQuestion(event.target.value)}
                placeholder="What should the peers investigate together, and what would change their minds?"
              />
            </label>
            <div className="button-row">
              <button type="button" className="button button--primary" onClick={create} disabled={busy}>
                {busy ? "Creating…" : "Create inquiry"} <ArrowRight size={16} aria-hidden="true" />
              </button>
            </div>
            <p className="field__help">
              This form starts with the question alone. To share documents with all participants,
              <Link to="/"> attach them on Home</Link> and choose Collective. Proposals stay sealed until all peers commit.
              Common sources and model settings can still lead to similar errors.
            </p>
          </section>

          <section aria-labelledby="collective-inquiries-heading">
            <div className="section-head">
              <h2 id="collective-inquiries-heading">Your inquiries</h2>
              <span className="muted">{overview.data?.inquiries.length || 0}</span>
            </div>
            {overview.loading ? <Skeleton lines={4} /> : null}
            {overview.error ? (
              <Callout tone="danger" title="The collective workspace could not be loaded">
                {overview.error.message}
              </Callout>
            ) : null}
            {!overview.loading && !overview.error && !overview.data?.inquiries.length ? (
              <EmptyState title="No collective inquiries yet">
                Ask a question above to create an editable, separately approved inquiry.
              </EmptyState>
            ) : null}
            <div className="collective-cards">
              {(overview.data?.inquiries || []).map((inquiry) => (
                <Link key={inquiry.id} to={`/collective/${inquiry.id}`} className="collective-card collective-card--link">
                  <div className="section-head">
                    <StateBadge state={inquiry.run?.state || inquiry.state} />
                    <span className="muted">{relativeTime(inquiry.updated_at)}</span>
                  </div>
                  <h3>{inquiry.title}</h3>
                  <p className="muted">{truncate(inquiry.question, 180)}</p>
                  <div className="collective-meta">
                    <span>{inquiry.participants.length} peers</span>
                    <span>{inquiry.calls}/{inquiry.max_calls} calls</span>
                    <span>{inquiry.approved ? "Approved" : "Not approved"}</span>
                  </div>
                </Link>
              ))}
            </div>
          </section>

          <section className="report-section" aria-labelledby="collective-sample-heading">
            <div className="section-head">
              <h2 id="collective-sample-heading">Archived sample</h2>
              <button type="button" className="text-link" onClick={() => setShowSample((value) => !value)}>
                {showSample ? "Hide sample" : "Show the sample"}
              </button>
            </div>
            <p className="field__help">
              The sample is a deterministic simulation. It uses the real ledger and protocol, but it
              never calls a provider and must not be read as research evidence.
            </p>
            {overview.data?.sample?.simulated ? (
              <p className="banner banner--sample">{overview.data.sample.label}</p>
            ) : null}
            {showSample && overview.data?.sample ? (
              <>
                <section className="report-section" aria-labelledby="collective-protocol">
                  <h3 id="collective-protocol">Protocol</h3>
                  <div className="protocol-grid">
                    <div><strong>Independent first round</strong><p>No same-round peer idea enters another researcher&apos;s proposal context.</p></div>
                    <div><strong>Rotating critique</strong><p>Each proposal receives one critique from a different participant.</p></div>
                    <div><strong>Preserved dissent</strong><p>Critiques and minority positions remain in the record; consensus is never manufactured.</p></div>
                  </div>
                </section>
                {(["proposal", "critique", "finding"] as const).map((kind) => (
                  <section key={kind} className="report-section" aria-labelledby={`collective-${kind}`}>
                    <div className="section-head">
                      <h3 id={`collective-${kind}`}>{kind === "finding" ? "Self-directed investigations" : kind === "critique" ? "Peer critiques" : "Independent proposals"}</h3>
                      <span className="muted">{grouped[kind]?.length || 0}</span>
                    </div>
                    {grouped[kind]?.length ? (
                      <div className="collective-cards">
                        {grouped[kind]!.map((artifact) => (
                          <article key={artifact.id} className="collective-card">
                            <div className="section-head">
                              <span className="tag">{kindLabel[artifact.kind] || artifact.kind}</span>
                              <span className="muted">{artifact.author}</span>
                            </div>
                            {Object.entries(artifact.payload).filter(([key]) => key !== "sources" && key !== "origin").map(([key, value]) => (
                              <div key={key} className="collective-field">
                                <h4>{key.replaceAll("_", " ")}</h4>
                                <p>{truncate(String(value), 700)}</p>
                              </div>
                            ))}
                            {artifact.target ? <p className="field__help">Targets {artifact.target}</p> : null}
                          </article>
                        ))}
                      </div>
                    ) : <p className="muted">No records of this kind in the archived sample.</p>}
                  </section>
                ))}
              </>
            ) : null}
          </section>
        </div>

        <aside className="collective-aside">
          <div className="summary-card">
            <h2>Equal standing, not consensus</h2>
            <p>
              Each peer has an independent agenda and one rotating critique. No participant has an
              editorial veto. Findings remain unverified agent reports unless a separate registered
              check establishes a scoped claim.
            </p>
            <ul className="summary-list">
              <li><Info size={15} aria-hidden="true" /> The first proposals are withheld until every participant commits</li>
              <li><LockKeyhole size={15} aria-hidden="true" /> No web, shell or credential tools</li>
              <li><FlaskConical size={15} aria-hidden="true" /> No scientific superiority claim</li>
            </ul>
          </div>
          <div className="summary-card summary-card--quiet">
            <h2>What is measured</h2>
            <p>
              Calls, accepted outputs, tokens, failures and dissent are recorded. Cost is shown as
              unknown when the provider does not report it. A completed round is not a verified
              discovery.
            </p>
          </div>
        </aside>
      </div>
    </div>
  );
}
