import { Discovery } from "../components/Discovery";
import { useState, type ReactNode } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { ArrowLeft, ArrowRight, Pencil, ShieldCheck } from "lucide-react";
import { api, ApiError, request } from "../api";
import { useWorkspace } from "../context";
import { useAsync, useDocumentTitle } from "../hooks";
import { newIdempotencyKey } from "../format";
import { Button, Skeleton } from "../components/ui";
import type { Draft } from "../types";
import { LocalMethod, type Material } from "./LocalPage";

type Attempt = {version:number; outcome:string; usage?:{input_tokens?:number; output_tokens?:number}};
type Transfer = {digest:string; policy:string; prompt:string; remaining:number; worker:{model:string;effort:string}};
type Inputs = {research_digest:string; version:number; files: Material[]; attempts:Attempt[]};

export function PlanPage() {
  const {draftId=""} = useParams();
  const navigate = useNavigate();
  const {provider}=useWorkspace();
  const draft=useAsync(()=>api.draft(draftId),[draftId]);
  const data=draft.data;
  useDocumentTitle(data?.title || "Review your plan");
  if (draft.error) return <div className="page"><p role="alert">{draft.error.message}</p><Button onClick={draft.reload}>Reload draft</Button></div>;
  if(!data)return <div className="page"><Skeleton lines={5}/></div>;
  if(data.project_id)return <div className="page"><Link className="text-link" to={"/projects/"+data.project_id}>Open started project</Link></div>;
  return <Review key={data.version} data={data} signedIn={!!provider?.signed_in_marker}
    open={id=>navigate("/projects/"+id)} update={draft.setData}/>;
}

function Outline({compact,children}:{compact:boolean;children:ReactNode}) {
  return compact ? <details><summary>Questions and research approach</summary>{children}</details> : <>{children}</>;
}

function Review({data,signedIn,open,update}:{data:Draft;signedIn:boolean;open:(id:string)=>void;update:(data:Draft)=>void}) {
  const path = "/api/drafts/"+data.id;
  const view=useAsync(()=>request<Inputs>(path+"/inputs"),[data.id,data.version]);
  const [busy,setBusy]=useState("");
  const [error,setError]=useState("");
  const [failure,setFailure]=useState("");
  const [refine,setRefine]=useState("");
  const [editing,setEditing]=useState(false);
  const [question,setQuestion]=useState(data.question);
  const [attachments,setAttachments]=useState(data.attachments);
  const [depth,setDepth]=useState(data.depth);
  const [transfer,setTransfer]=useState<Transfer|null>(null);
  const [consent,setConsent]=useState(false);
  const navigate=useNavigate();
  const plan=data.plan;
  const method = new URLSearchParams(location.search).get("method");
  const showLocal = !!data.attachments.length && method!=="individual";
  const compact = showLocal && !plan?.model && !data.clarification && !plan?.clarifying_question;
  const [localVisible,setLocalVisible]=useState(showLocal);
  const attempts=view.data?.attempts || [];
  const remoteSources=data.sources.some(source=>!source || typeof source!=="object" ||
    !("text" in source) || typeof source.text!=="string");
  const pending=data.clarification || plan?.clarifying_question;
  const uncertain=attempts.some(a=>a.outcome==="unknown");
  const stale=view.data && view.data.version!==data.version;
  const blocked=!!busy || !view.data || !!stale || editing || !!refine.trim();
  const disabled=blocked || !signedIn || uncertain || view.data?.files.some(file=>file.error);
  const failed=data.plan_status==="failed" || (!!error && failure==="generate");
  const refinement=refine.trim() || undefined;
  async function perform(name:string,operation:()=>Promise<void>){
    setBusy(name);setError("");setConsent(false);
    try{ await operation(); }
    catch(e){
      setFailure(name);
      setError(e instanceof Error ? e.message : "The request failed. Reload the saved draft.");
      setTransfer(null);
      if(name==="generate" || name==="start") {
        try{const fresh=await api.draft(data.id);if(fresh.version!==data.version)update(fresh);else await view.reload()}catch{ /* retain review */ }
      }
    }finally{setBusy("")}
  }
  function save(){
    void perform("save",async()=>{
      const d=await api.patchDraft(data.id,{question,depth,attachments,version:data.version});
      try { update(await api.planDraft(d.id,{version:d.version,provisional:true})); }
      catch{ update(d); }
    });
  }
  function local(){
    void perform("outline",async()=>update(await api.planDraft(data.id,{version:data.version,provisional:true,refine:refinement})));
  }
  function review(){
    void perform("review",async()=>setTransfer(await request<Transfer>(path+"/review",{
      method:"POST",body:JSON.stringify({version:data.version,refine:refinement})})));
  }
  function generate(){
    if(!transfer)return;
    void perform("generate",async()=>update(await api.planDraft(data.id,{version:data.version,refine:refinement,
      grant:{authorized:true,policy:transfer.policy,digest:transfer.digest}})));
  }
  function launch(){
    if(!consent || disabled || pending || failed || !plan)return;
    void perform("start",async()=>{
      if (!view.data?.research_digest) throw new Error("Reload to review this transfer.");
      const project=await api.launchDraft(data.id,data.version,view.data.research_digest);
      try{await api.startRun(project.id,newIdempotencyKey())}
      catch(e){if(!(e instanceof ApiError && e.code==="ALREADY_RUNNING"))throw e}
      open(project.id);
    });
  }
  return <div className="page bench review-page">
    <div className="section-head">
      <Link className="text-link" to="/"><ArrowLeft size={16}/> New research</Link>
      <span className="eyebrow">Saved · Revision {data.version}</span>
    </div>
    <h1>{plan?.model || data.question.length>250 ? plan?.title || data.title : data.question}</h1>
    {(plan?.model || data.question.length>250) && data.question!==plan?.title && data.question.replace(/[?!.]+$/,"")!==plan?.title && <p className="finding-lead">{data.question}</p>}
    <div className="action-line">
      <span className="good"><ShieldCheck size={16} aria-hidden="true"/>{plan?.model ? "Provider-generated plan" : "Local outline"} · {data.sources.length ? "Registered sources" : "Browsing off"}</span>
      <Button size="sm" variant="secondary" disabled={!!busy} onClick={()=>{setEditing(!editing);setConsent(false);setTransfer(null)}}>
        <Pencil size={14} aria-hidden="true"/>{editing ? "Cancel edit":"Edit question and files"}</Button>
    </div>
    {editing && <section className="edit-brief">
      <label>Current question<textarea value={question} maxLength={4000} onChange={e=>setQuestion(e.target.value)}/></label>
      <label>Research depth<select value={depth} onChange={e=>setDepth(e.target.value)}>
        <option value="quick">Quick</option><option value="deep">Deep</option><option value="extended">Extended</option></select></label>
      {attachments.map((file,i)=><div key={i}>
        <label>Excerpt from {file.name}<textarea rows={5} value={file.text}
          onChange={e=>setAttachments(attachments.map((f,j)=>i===j?{...f,text:e.target.value}:f))}/></label>
        <button className="text-link" onClick={()=>setAttachments(attachments.filter((_,j)=>j!==i))}>Remove {file.name}</button></div>)}
      <p>To change the research title, use the working title field in <Link className="text-link" to={`/new/${data.id}/protocol`}>advanced settings</Link> after saving.</p>
      <p>Saving resets approval. A changed question starts with a fresh outline and clears previous constraints.</p>
      <Button onClick={save} disabled={!question.trim() || !!busy}>Save and review locally</Button>
    </section>}
    {error && !failed && <p role="alert">{error}</p>}
    {(stale || view.error) && <p role="alert">The input review is out of date. <button className="text-link" onClick={()=>location.reload()}>Reload draft</button></p>}
    {busy && <p role="status">{busy==="generate"?"Waiting for the approved planning turn…":busy==="start"?"Checking provider and starting…":"Saving review…"}</p>}
    {failed && <div role="alert"><h2>We could not draft the plan</h2>
      {error && <p>{error}</p>}
      <p>Review the attempt history before deciding whether to continue locally.</p>
      <Button onClick={local} disabled={!!busy}>Continue with a provisional plan</Button></div>}
    {uncertain && <p role="status">A planning turn may have run. No replacement has started. Local checks are still available. Inspect the reservation offline with <code>commons-gui reconcile-plan {data.id}</code>.</p>}
    <Discovery scope={data.id} version={data.version} attachments={data.attachments} disabled={blocked || !!transfer || consent} update={update}/>
    {!!data.attachments.length && !showLocal &&
      <button className="text-link" aria-expanded={localVisible} onClick={()=>setLocalVisible(!localVisible)}>
        {localVisible?"Hide":"Show"} local analysis options
      </button>}
    <div className={localVisible ? "plan-columns" : "review-single"}>
      {localVisible && <section>
        {!view.data ? <Skeleton lines={4}/> : <LocalMethod files={view.data.files} draft={data} disabled={blocked}/>}
      </section>}
      <section className="review-controls">
        {pending && <div className="change-note"><h2>One decision before research</h2>
          <p>{pending}</p><p>{plan?.clarification_reason}</p></div>}
        {plan && !failed && <Outline compact={compact}>
          <h2>What we will investigate</h2>
          <ol>{plan.subquestions.map((q,i)=><li key={i}>{q}</li>)}</ol>
          <details open={!!plan.model}><summary>How we will work</summary>
            <p>{plan.objective}</p><p>{plan.approach}</p><p>{plan.evidence_note}</p>
            <p>{plan.uncertainty}</p>
            {plan.constraints.map(v=><p key={v}>{v}</p>)}
            {plan.claims_to_examine.map(c=><p key={c.statement}>{c.statement} · {c.why}</p>)}
            <ul>{plan.deliverables.map(d=><li key={d}>{d}</li>)}</ul>
          </details>
        </Outline>}
        {plan?.requires_external_sources && <p role="status">This question needs outside sources. Supply them before relying on the answer.</p>}
        {!!data.refinements?.length && <div className="change-note"><strong>Changes you requested</strong>
          {data.refinements.map((v,i)=><p key={i}>{i+1}. {v}</p>)}</div>}
        <label>{pending ? "Answer or explicit assumption" : "Refine the plan"}
          <textarea rows={2} maxLength={2000} disabled={!!busy || editing} value={refine}
            placeholder="Add a date range, scope or constraint…" onChange={e=>{setRefine(e.target.value);setTransfer(null);setConsent(false)}}/></label>
        {(refinement || !plan) && <Button disabled={!!busy || editing} variant="secondary" onClick={local}>Update local outline</Button>}
        <h2>Optional AI research · {data.depth}</h2>
        <p>{data.attachments.length ? "All supplied files + reasoning" : data.sources.length ? "Registered sources + reasoning" : "Reasoning only"} · {data.allowance.turns} research turns maximum over {data.allowance.rounds} {data.allowance.rounds===1?"round":"rounds"}. Workers cannot browse.</p>
        {!data.attachments.length && !data.sources.length && <p className="muted">
          For current facts, add evidence first. Without it, a model can only offer an interpretation.
        </p>}
        {!!data.attachments.length && !localVisible && <ul>{data.attachments.map((a,i)=>
          <li key={i}>{a.name} · {Array.from(a.text).length} characters</li>)}</ul>}
        <p className="muted">Codex · {data.workers.investigator.model} ({data.workers.investigator.effort}) · {attempts.length} of 3 planning turns reserved.</p>
        {!!attempts.length && <ol>{attempts.map(a=><li key={a.version}>Revision {a.version} · {a.outcome} · {a.usage?.input_tokens ?? "unknown"} input / {a.usage?.output_tokens ?? "unknown"} output tokens</li>)}</ol>}
        {!signedIn ? <p><Link className="text-link" to="/settings">Set up Codex</Link> to use AI planning or research.</p> :
          <Button disabled={!!busy || !view.data || !!stale || editing || uncertain || attempts.length>=3 || view.data.files.some(f=>f.error)}
            variant="secondary" onClick={review}>Review AI planning request</Button>}
        {transfer && <div className="edit-brief">
          <h3>One planning turn</h3>
          <p>Send the prompt below to Codex using {transfer.worker.model} ({transfer.worker.effort}). All {data.attachments.length} attachments included. No tools or other projects. The provider may retain this request. Consumption and monetary cost can be unknown.</p>
          <pre tabIndex={0}>{transfer.prompt}</pre>
          <Button disabled={!!busy || !transfer.remaining} onClick={generate}>Approve and send one turn</Button>
          <Button variant="quiet" onClick={()=>setTransfer(null)}>Cancel</Button>
        </div>}
        {!!data.revisions?.length && <details><summary>Earlier draft revisions</summary>
          <p>Earlier questions stay local and are excluded from new instructions.</p>
          {data.revisions.map(r=><p key={r.version}>Revision {r.version} · {r.question}<br/><code>{r.sha256}</code></p>)}
        </details>}
        <details><summary>Protocol and limits</summary>
          <p>{plan?.model ? "Provider-generated plan":"Provisional, not generated intelligence"}</p>
          <p>Investigator · {data.workers.investigator.model} ({data.workers.investigator.effort})</p>
          <p>Separate reviewer · {data.workers.reviewer.model} ({data.workers.reviewer.effort})</p>
          <p>At most {data.allowance.attempts_per_assignment} attempts per assignment. Turn limits do not cap dollars or tokens.</p>
          <pre tabIndex={0}>{data.charter_text}</pre>
          <Link className="text-link" to={`/new/${data.id}/protocol`}>Advanced protocol editor</Link>
        </details>
        {remoteSources && <p>Review the registered source destinations and permissions in the advanced protocol editor before starting.</p>}
        {signedIn && !remoteSources && <details className="review-transfer">
          <summary>Review research transfer</summary>
          <p>Codex receives the brief, all {data.attachments.length} attached files, {data.sources.length} registered sources and prior outputs from this project.
            Local analysis selections do not exclude files from transfer. The provider may retain content. Cost and token use can be unknown.</p>
          <p>Separate review by {data.workers.reviewer.model} ({data.workers.reviewer.effort}). A review alone cannot establish truth.</p>
          <details><summary>Full research request</summary>
          <pre tabIndex={0}>{JSON.stringify({question:data.question,brief:data.charter_text,files:data.attachments,
            workers:data.workers,allowance:data.allowance,sources:data.sources,checks:data.qualification},null,2)}</pre></details>
          <label className="check"><input type="checkbox" disabled={!!disabled || !!pending || !plan || failed} checked={consent}
            onChange={e=>setConsent(e.target.checked)}/>I understand my question and included material will be sent to Codex. Authorize up to {data.allowance.turns} research turns, separate from planning.</label>
          <Button onClick={launch} disabled={!consent || !!disabled || !!pending || !plan || failed}>Start research <ArrowRight size={16}/></Button>
        </details>}
        <details><summary>Delete this draft</summary>
          <p>Saved results, backup copies, planning usage receipts and provider records are retained separately.</p>
          <Button variant="danger" disabled={!!busy} onClick={()=>perform("delete",async()=>{await api.deleteDraft(data.id,data.version);navigate("/")})}>Delete local draft</Button>
        </details>
      </section>
    </div>
  </div>;
}
