import { LocalList } from "./LocalPage";
import { useRef, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { ArrowRight, ArchiveRestore, FileUp, Search, X } from "lucide-react";
import { api } from "../api";
import { useAsync, useDebouncedValue, useDocumentTitle } from "../hooks";
import { relativeTime, truncate } from "../format";
import { Button, Callout, EmptyState, EvidenceBadge, Skeleton, StateBadge } from "../components/ui";
import { useToast } from "../components/Toast";
import type { ProjectSummary, SearchResult } from "../types";

export function LibraryPage() {
  useDocumentTitle("Library");
  const navigate = useNavigate();
  const { notify } = useToast();
  const [query, setQuery] = useState("");
  const debounced = useDebouncedValue(query, 300);
  const [filter, setFilter] = useState<"all" | "attention" | "qualified" | "contradicted" | "blocked" | "unverified" | "preregistered" | "exploratory" | "sample">("all");
  const [offset,setOffset] = useState(0);
  const drafts = useAsync(() => api.drafts(), []);
  const matches = drafts.data?.drafts.filter(draft=>!draft.project_id &&
    draft.title.toLocaleLowerCase().includes(debounced.trim().toLocaleLowerCase())) || [];
  const projects = useAsync(() => api.projects(offset), [offset]);
  const search = useAsync<{ results: SearchResult[]; more?:boolean; incomplete?:boolean }>(
    () => (debounced.trim() ? api.search(debounced.trim(),offset) : Promise.resolve({ results: [] })),
    [debounced,offset],
  );
  const active = debounced.trim() ? search : projects;
  const [restore, setRestore] = useState<{ token: string; preview: ProjectSummary } | null>(null);
  const [uploading, setUploading] = useState(false);
  const [restoreError, setRestoreError] = useState<string | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);

  const filtered = (projects.data?.projects || []).filter((project) => {
    if (filter === "attention") return ["blocked","paused","interrupted","needs_reconciliation","failed","awaiting_connection"].includes(project.state);
    if (filter === "qualified") return project.result_status === "qualified";
    if (filter === "contradicted") return project.result_status === "contradicted";
    if (filter === "blocked") return project.result_status === "blocked";
    if (filter === "unverified") return project.result_status === "unqualified";
    if (filter === "preregistered") return project.counts.rounds === 0 && project.profile === "verified";
    if (filter === "exploratory") return project.counts.rounds === 0 && project.profile === "exploratory";
    if (filter === "sample") return project.demo;
    return true;
  });

  async function upload(file: File) {
    setUploading(true);
    setRestoreError(null);
    try {
      const result = await api.uploadArchive(file);
      setRestore({ token: result.token, preview: result.preview });
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : "The archive was rejected.";
      setRestoreError(message);
      notify(message, "danger");
    } finally {
      setUploading(false);
      if (fileRef.current) fileRef.current.value = "";
    }
  }

  async function commit() {
    if (!restore) return;
    setUploading(true);
    setRestoreError(null);
    try {
      const project = await api.commitArchive(restore.token);
      setRestore(null);
      notify("Archive restored as a new project.", "success");
      navigate(`/projects/${project.id}`);
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : "The archive could not be restored.";
      setRestoreError(message);
      notify(message, "danger");
    } finally {
      setUploading(false);
    }
  }

  return (
    <div className="page">
      <header className="page-head">
        <div>
          <p className="eyebrow">Durable research record</p>
          <h1>Library</h1>
          <p className="page-head__lede">Find investigations, claims and sources across this local workspace.</p>
        </div>
        <div className="page-head__actions recovery-links">
          <Link className="button button--secondary" to="/library/recovery">Decision recovery</Link>
          <input
            ref={fileRef} type="file" accept=".zip,application/zip" className="sr-only"
            aria-label="Choose a Commons archive to restore"
            onChange={(event) => {
              const file = event.target.files?.[0];
              if (file) void upload(file);
            }}
          />
          <Button variant="secondary" onClick={() => fileRef.current?.click()} busy={uploading}>
            <FileUp size={16} aria-hidden="true" /> Restore archive
          </Button>
        </div>
      </header>

      {(active.data?.incomplete || active.error) && <p role="alert">Some records could not be read. <Button variant="quiet" onClick={active.reload}>Retry</Button></p>}
      {(offset>0 || active.data?.more) && <div className="action-line">
        <span>Page {offset/50+1} · Filters apply to this page</span>
        <Button variant="secondary" disabled={!offset} onClick={()=>setOffset(offset-50)}>Previous page</Button>
        <Button variant="secondary" disabled={!active.data?.more} onClick={()=>setOffset(offset+50)}>Next page</Button>
      </div>}

      <div className="search-row">
        <label className="search-field">
          <Search size={18} aria-hidden="true" />
          <span className="sr-only">Search the library</span>
          <input
            type="search" value={query} maxLength={200}
            placeholder="Search titles, claims, sources and limitations"
            onChange={(event) => {setOffset(0);setQuery(event.target.value)}}
          />
          {query ? (
            <button type="button" className="icon-button" onClick={() => {setQuery("");setOffset(0)}} aria-label="Clear search">
              <X size={16} aria-hidden="true" />
            </button>
          ) : null}
        </label>
        {!debounced.trim() && <div className="filter-row" role="group" aria-label="Filter projects">
          {([
            ["all", "All"], ["attention","Needs attention"], ["qualified", "Qualified"], ["contradicted", "Contradicted"],
            ["blocked", "Blocked"], ["unverified", "Unverified"], ["preregistered", "Preregistered"],
            ["exploratory", "Exploratory"], ["sample", "Sample"],
          ] as const).map(([id, label]) => (
            <button key={id} type="button" className={`filter ${filter === id ? "filter--active" : ""}`}
              aria-pressed={filter === id} onClick={() => setFilter(id)}>
              {label}
            </button>
          ))}
        </div>}
      </div>

      {drafts.error && <p role="alert">Drafts could not load. <Button variant="quiet" onClick={drafts.reload}>Retry drafts</Button></p>}
      {!!matches.length && <details className="draft-browser">
        <summary>Saved drafts ({matches.length})</summary>
        <ul className="draft-list">
          {matches.map(d=><li key={d.id}><Link className="draft-row" to={"/new/"+d.id}>
            <span>{d.title}</span><span className="muted">Revision {d.version} · {relativeTime(d.updated_at)}</span>
          </Link></li>)}
        </ul>
      </details>}
      <LocalList query={debounced} key={debounced}/>
      {restoreError ? <Callout tone="danger" title="Archive not restored">{restoreError}</Callout> : null}
      {restore ? (
        <div className="restore-preview" role="region" aria-labelledby="restore-heading">
          <div className="section-head">
            <h2 id="restore-heading"><ArchiveRestore size={18} aria-hidden="true" /> Restore preview</h2>
            <span className="badge badge--unknown">Validated</span>
          </div>
          <p>
            <strong>{restore.preview.title}</strong> · {restore.preview.state} · {restore.preview.counts.rounds} reviewed round(s)
          </p>
          <p className="field__help">
            The archive manifest, SQLite integrity, reconstructed report and qualification receipts were
            checked. Restoring reuses the archived project identity only when it is safe and not already
            present; nothing is overwritten.
          </p>
          <div className="button-row">
            <Button onClick={commit} busy={uploading}>Restore as new project</Button>
            <Button variant="quiet" onClick={() => setRestore(null)}>Cancel</Button>
          </div>
        </div>
      ) : null}

      {debounced.trim() ? (
        <section aria-labelledby="results-heading">
          <div className="section-head">
            <h2 id="results-heading">Search results</h2>
            <span className="muted">{search.data?.results.length || 0} match(es)</span>
          </div>
          {search.loading ? <Skeleton lines={5} /> : null}
          {!search.loading && search.data?.results.length === 0 ? (
            <EmptyState title="No matching projects">Try a different term. Search stays within this local workspace.</EmptyState>
          ) : null}
          <ul className="search-results">
            {search.data?.results.map((result) => (
              <li key={`${result.project_id}-${result.field}`}>
                <Link to={`/projects/${result.project_id}`} className="search-result">
                  <div>
                    <span className="tag">{result.field}</span>
                    <strong>{result.title}</strong>
                    <p>{truncate(result.snippet, 240)}</p>
                  </div>
                  <ArrowRight size={16} aria-hidden="true" />
                </Link>
              </li>
            ))}
          </ul>
        </section>
      ) : (
        <section aria-labelledby="projects-heading">
          <div className="section-head">
            <h2 id="projects-heading">Projects</h2>
            <span className="muted">{filtered.length}</span>
          </div>
          {projects.loading ? <Skeleton lines={7} /> : null}
          {!projects.loading && filtered.length === 0 ? (
            <EmptyState title="No projects in this view">
              Start a new investigation or change the filter. The sample workspace is always available.
            </EmptyState>
          ) : null}
          <ul className="project-list project-list--library">
            {filtered.map((project) => (
              <li key={project.id}>
                <Link to={`/projects/${project.id}`} className="project-row">
                  <div className="project-row__main">
                    <div className="project-row__badges">
                      <StateBadge state={project.state} demo={project.demo} />
                      <EvidenceBadge
                        disposition={project.result_status === "blocked" ? "blocked"
                          : project.result_status === "contradicted" ? "contradicted"
                            : project.result_status === "qualified" ? "qualified"
                              : project.result_status === "unqualified" ? "unqualified"
                                : project.profile === "verified" ? "unqualified" : "exploratory"}
                        label={project.result_status === "blocked" ? "Blocked"
                          : project.result_status === "contradicted" ? "Contradicted"
                            : project.result_status === "qualified" ? "Qualified"
                              : project.result_status === "unqualified" ? "Unverified"
                                : project.profile === "verified" ? "Preregistered" : "Exploratory"} />
                      {project.any_severe_failure ? <span className="tag">Severe failure</span> : null}
                      {project.parent ? <span className="tag">Follow-up</span> : null}
                    </div>
                    <span className="project-row__title">{project.title}</span>
                    <span className="project-row__question">{truncate(project.question, 150)}</span>
                    <span className="project-row__counts">
                      {project.counts.supported} supported · {project.counts.contradicted} contradicted ·{" "}
                      {project.counts.insufficient + project.counts.unresolved} open
                    </span>
                  </div>
                  <div className="project-row__meta">
                    <time>{relativeTime(project.updated_at)}</time>
                    <ArrowRight size={16} aria-hidden="true" />
                  </div>
                </Link>
              </li>
            ))}
          </ul>
        </section>
      )}
    </div>
  );
}
