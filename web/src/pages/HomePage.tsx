import { useRef, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { ArrowRight, FileText, FlaskConical, Globe, Table2, Paperclip, X } from "lucide-react";
import { api, ApiError } from "../api";
import { useWorkspace } from "../context";
import { useAsync, useDocumentTitle } from "../hooks";
import { relativeTime, truncate } from "../format";
import { Composer } from "../components/Composer";
import { StateBadge, Callout, EmptyState, Skeleton } from "../components/ui";
import { LocalList } from "./LocalPage";
import type { Attachment, Draft, ProjectSummary } from "../types";

const examples = [
  {
    label: "Compare rates", icon: Table2,
    question: "Did output per hour rise at both sites? Could a change in the mix of hours explain the overall result?",
    files: [{name:"example.csv",text:"site,period,hours,units\nA,before,20,200\nB,before,80,400\nA,after,80,720\nB,after,20,80"}],
  },
  {
    label: "Compare documents", icon: FileText,
    question: "Do these notices agree? Compare the phrase “open on weekends” in context.",
    files: [{name:"spring.txt", text:"The library is open on weekends."},
      {name:"autumn.txt", text:"During repairs the library is not open on weekends."}],
  },
  {label:"Plan a literature search",icon:Globe, question:"How does tree cover affect urban heat islands?",files:[]},
];

const depths = [
  { id: "quick", label: "Quick", hint: "One reviewed round · up to 4 AI turns" },
  { id: "deep", label: "Deep", hint: "Thorough review · up to 3 rounds and 8 AI turns" },
  { id: "extended", label: "Extended", hint: "Complex questions · up to 4 rounds and 14 AI turns" },
];

const TEXT_EXTENSIONS = /\.(txt|md|markdown|csv|json|log|ya?ml)$/i;
const MAX_ATTACHMENT_TOTAL = 12_000;

export function HomePage() {
  useDocumentTitle("");
  const navigate = useNavigate();
  const { provider, status } = useWorkspace();
  const [reading, setReading] = useState(false);
  const [excluded, setExcluded] = useState<string[]>([]);
  const [question, setQuestion] = useState("");
  const [depth, setDepth] = useState("deep");
  const [attachments, setAttachments] = useState<Attachment[]>([]);
  const [busy, setBusy] = useState(false);
  const [method,setMethod] = useState("recommend");
  const [sources,setSources] = useState(false);
  const [share,setShare] = useState(false);
  const collective = method === "collective";
  const local = method === "local" || (method === "recommend" && attachments.length > 0);
  const [error, setError] = useState<string | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const projects = useAsync<{ projects: ProjectSummary[] }>(() => api.projects(), []);
  const drafts = useAsync<{ drafts: Draft[] }>(() => api.drafts(), []);
  const recent = (projects.data?.projects || []).filter((item) => !item.demo).slice(0, 4);
  const openDrafts = (drafts.data?.drafts || []).filter((item) => !item.project_id).slice(0, 3);
  const demo = projects.data?.projects.find((item) => item.demo);

  async function attach(files: FileList | null) {
    if (!files || files.length === 0) return;
    setError(null);
    setReading(true);
    setShare(false);
    const next = [...attachments];
    const rejected: string[] = [];
    let total = next.reduce((sum, item) => sum + Array.from(item.text).length, 0);
    try {
      for (const file of Array.from(files)) {
        try {
          if (next.length >= 5) throw new Error("Five-file limit. Remove a file first.");
          if (!TEXT_EXTENSIONS.test(file.name)) throw new Error("Choose a text, CSV or JSON file.");
          if (file.size > 24_000 || file.name.length > 200) throw new Error("Use a shorter name or a file under 24 KB.");
          const text = new TextDecoder("utf-8", {fatal: true, ignoreBOM: true}).decode(await file.arrayBuffer());
          const length = Array.from(text).length;
          if (!text.trim() || text.includes("\0")) throw new Error("Supply nonempty plain text.");
          if (length > 6000 || total + length > MAX_ATTACHMENT_TOTAL)
            throw new Error("Use an excerpt of up to 6,000 characters per file and 12,000 total.");
          next.push({name: file.name, text});
          total += length;
        } catch (cause) {
          rejected.push(file.name + " — " + (cause instanceof Error ? cause.message : "Cannot read UTF-8 text."));
        }
      }
      setAttachments(next);
      setExcluded(old => [...old, ...rejected]);
    } finally {
      setReading(false);
      if (fileInput.current) fileInput.current.value = "";
    }
  }

  async function submit() {
    if (!question.trim() || reading || excluded.length || busy) return;
    setBusy(true);
    setError(null);
    try {
      if (collective) {
        if (attachments.length && !share) {
          setError("Confirm the common evidence or remove the attachments.");
          return;
        }
        const inquiry = await api.createCollective({
          question:question.trim(),
          ...(attachments.length ? {evidence:attachments.map(file => ({title:file.name,text:file.text}))} : {}),
        });
        window.sessionStorage.removeItem("commons.draft.home");
        navigate("/collective/" + inquiry.id);
        return;
      }
      if (local && !attachments.length && !sources) {
        setError("Attach a CSV or text file, or choose Find sources to collect material first.");
        return;
      }
      const draft = await api.createDraft(question.trim(), {
        depth,
        attachments,
        preview_local: true,
      });
      window.sessionStorage.removeItem("commons.draft.home");
      const params = new URLSearchParams();
      if(sources) params.set("sources","open");
      if(method!=="recommend") params.set("method", method);
      navigate("/new/"+draft.id+(params.size ? "?"+params : ""));
    } catch (caught) {
      window.sessionStorage.setItem("commons.draft.home",question);
      const message = caught instanceof ApiError ? caught.message : "The draft could not be saved.";
      setError(message);

    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="page page--home">
      <section className="hero hero--intent" aria-labelledby="home-heading">
        <p className="eyebrow">The Commons · Research workspace</p>
        <h1 id="home-heading">What do you want to understand?</h1>
        <p className="hero__lede">
          Start with a question. Review the plan before anything leaves your device.
        </p>
        <Composer
          submitLabel={collective ? "Review collective" : "Review plan"}
          value={question}
          onChange={setQuestion}
          onSubmit={submit}
          busy={busy || reading || !!excluded.length}
          storageKey="commons.draft.home"
          hint={attachments.length
            ? `${attachments.length} attachment${attachments.length === 1 ? "" : "s"} included`
            : "Local preview · Web off"}
        />
        <div className="composer-tools" aria-label="Research options">
          <select aria-label="Research method" disabled={busy || reading} value={method} onChange={e=>{
            setMethod(e.target.value);
            setShare(false);
            if(e.target.value==="collective") setSources(false);
            setError(null);
          }}>
            <option value="recommend">Recommended</option>
            <option value="local">Local analysis</option>
            <option value="individual">Individual research</option>
            <option value="collective">Collective · Experimental</option>
          </select>
          {!collective && <button disabled={busy} type="button" className="attach-button" aria-pressed={sources}
            onClick={()=>setSources(!sources)}>
            <Globe size={16} aria-hidden="true"/> Find sources or add URL
          </button>}
          <button disabled={reading || busy} type="button" className="attach-button" onClick={() => fileInput.current?.click()}>
            <Paperclip size={15} aria-hidden="true" /> Attach text
          </button>
          <input
            ref={fileInput}
            type="file"
            accept=".txt,.md,.markdown,.csv,.json,.log,.yaml,.yml,text/*"
            disabled={reading || busy}
            multiple
            hidden
            onChange={(event) => void attach(event.target.files)}
          />
        </div>
        {attachments.length ? (
          <ul className="attachment-list" aria-label="Attached text files">
            {attachments.map((item, index) => (
              <li key={`${item.name}-${index}`} className="attachment-chip">
                <FileText size={14} aria-hidden="true" />
                <span>{item.name}</span>
                <span className="muted">{Array.from(item.text).length.toLocaleString()} chars</span>
                <button
                  type="button"
                  disabled={reading || busy}
                  aria-label={`Remove ${item.name}`}
                  onClick={() => {setShare(false);setAttachments((current) => current.filter((_, i) => i !== index))}}
                >
                  <X size={13} aria-hidden="true" />
                </button>
              </li>
            ))}
          </ul>
        ) : null}
        {reading && <p role="status">Reading your files…</p>}
        {!!excluded.length && <div role="alert" className="exclusions">
          <strong>Excluded files</strong>
          {excluded.map((item, i) => <p key={i}>{item}</p>)}
          <button className="text-link" onClick={() => setExcluded([])}>Continue without these files</button>
        </div>}
        {error ? <p className="field-error" role="alert">{error}</p> : null}
        <div className="method-choice">
          {!local && !collective && <div className="depth-picker" role="radiogroup" aria-label="Research depth">
            {depths.map(option=>
              <label className={"depth-chip"+(option.id===depth?" depth-chip--active":"")} key={option.id}>
                <input type="radio" name="depth" checked={depth===option.id}
                  aria-checked={depth===option.id} onChange={()=>setDepth(option.id)} disabled={busy}/>
                {option.label}
              </label>)}
          </div>}
          <p role="status">{collective
            ? "Compare independent ideas and dissent. Review participants and their shared allowance next. No browsing."
            : local ? attachments.some(a=>/\.csv$/i.test(a.name))
              ? "Compare group rates across two periods. Choose columns before calculating locally."
              : "Locate exact phrases and compare passages locally. Supply text to begin."
            : "Individual research · " + depths.find(d=>d.id===depth)?.hint}</p>
          {collective && !!attachments.length && <label className="check">
            <input type="checkbox" checked={share} onChange={e=>setShare(e.target.checked)}/>
            Include all listed files as common evidence for every participant if I later approve research.
          </label>}
          <p className="capability-note">{sources
            ? "Choose a public query or HTTPS address on the next screen. Each search needs separate permission."
            : "Live public-web retrieval is not enabled by default."}</p>
        </div>
        {!provider?.signed_in_marker && <p className="muted">Local checks need no account. <Link className="text-link" to="/settings">Set up optional AI <ArrowRight size={14}/></Link></p>}
        {!attachments.length && !question && !reading && !collective &&
          <div className="samples" aria-label="Example questions">
            {examples.map(example => <button key={example.label} className="sample-chip" onClick={()=>{
              setQuestion(example.question);
              setAttachments(example.files);
              setSources(!example.files.length);
              setMethod("recommend");
              setError(null);
              document.getElementById("composer-input")?.focus();
            }}><example.icon size={17} aria-hidden="true"/>{example.label}</button>)}
          </div>}
        {status?.demo_error ? (
          <Callout tone="caution" title="Sample workspace unavailable">{status.demo_error}</Callout>
        ) : null}
      </section>

      {(drafts.error || projects.error) && <p role="alert">Some saved work could not load.
        <button className="button button--quiet" onClick={()=>{void drafts.reload();void projects.reload()}}>Retry</button></p>}
      <LocalList recent />
      <section className="home-columns" aria-label="Workspace overview">
        <div className="home-column">
          <div className="section-head">
            <h2>Recent research</h2>
            <Link to="/library" className="text-link">View library</Link>
          </div>
          {projects.loading ? <Skeleton lines={4} /> : null}
          {!projects.loading && !projects.error && recent.length === 0 ? (
            <EmptyState title="No investigations yet">
              Ask a question above. The plan appears before anything runs.
            </EmptyState>
          ) : null}
          <ul className="project-list">
            {recent.map((project) => (
              <li key={project.id}>
                <Link to={`/projects/${project.id}`} className="project-row">
                  <div className="project-row__main">
                    <span className="project-row__title">{project.title}</span>
                    <span className="project-row__question">{truncate(project.question, 110)}</span>
                  </div>
                  <div className="project-row__meta">
                    <StateBadge state={project.state} demo={project.demo} />
                    <time dateTime={project.updated_at || undefined}>{relativeTime(project.updated_at)}</time>
                  </div>
                </Link>
              </li>
            ))}
          </ul>
        </div>

        <div className="home-column">
          <div className="section-head">
            <h2>Continue a draft</h2>
          </div>
          {drafts.loading ? <Skeleton lines={2}/> : drafts.error ? null : openDrafts.length === 0 ? (
            <p className="muted">Plans you have not started appear here.</p>
          ) : (
            <ul className="draft-list">
              {openDrafts.map((draft) => (
                <li key={draft.id}>
                  <Link to={`/new/${draft.id}`} className="draft-row">
                    <span>{draft.title}</span>
                    <span className="muted">{relativeTime(draft.updated_at)}</span>
                  </Link>
                </li>
              ))}
            </ul>
          )}

          {demo ? (
            <div className="sample-panel">
              <div className="sample-panel__eyebrow"><FlaskConical size={15} aria-hidden="true" /> Sample workspace</div>
              <h3>{demo.title}</h3>
              <p>
                A complete simulated investigation with a registered claim, an independent review and
                a rejected negative control. No provider was called.
              </p>
              <Link className="button button--secondary button--sm" to={`/projects/${demo.id}`}>
                Inspect the sample <ArrowRight size={15} aria-hidden="true" />
              </Link>
            </div>
          ) : null}

          <div className="principles">
            <h2>How it works</h2>
            <ol className="principles-steps">
              <li><span>1</span><div><strong>You set the intent</strong><p>Ask a question, paste a prompt, or attach text.</p></div></li>
              <li><span>2</span><div><strong>Commons drafts the method</strong><p>Review a local outline. You can authorize a separate AI planning turn.</p></div></li>
              <li><span>3</span><div><strong>You start it</strong><p>Check material locally or review what a provider would receive.</p></div></li>
            </ol>
          </div>
        </div>
      </section>
    </div>
  );
}
