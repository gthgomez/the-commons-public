import { useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { api, privateDownload, request } from "../api";
import { newIdempotencyKey } from "../format";
import { useAsync } from "../hooks";
import type { Attachment, Draft } from "../types";
import { Button } from "./ui";
import "./discovery.css";

type Lead = {url:string; title:string; publisher:string; author:string; published:string; study:string};
type Snapshot = Lead & {id:string; passages:string[]; retrieved:string; sha256:string;
  raw_sha256:string; coverage:string; duplicate_of?:string};
type Run = {id:string; status:string; error:string; excluded:number; attempts:unknown[];
  grant:null|{provider?:string;query?:string;action:string}; leads:Lead[]; snapshots:Snapshot[]};
type Props = {scope:string; version:number; disabled:boolean; attachments:Attachment[]; update:(draft:Draft)=>void};
type Command = Record<string, unknown>;

function Citation({item}:{item:Lead}) {
  return <span className="source-citation"><strong>{item.title || item.url}</strong>
    <span>{[item.author,item.publisher,item.published].filter(Boolean).join(" · ")}</span>
    <span>{item.url}</span></span>;
}

function Candidates({run,locked,execute}:{run:Run;locked:boolean;execute:(grant:Command)=>void}) {
  const [indices,select]=useState<number[]>([]);
  const local=run.grant?.provider==="crossref";
  return <fieldset disabled={locked}>
    <legend>Choose up to three {local?"records":"pages"} in relevance order</legend>
    {run.leads.map((item,i)=><label className="check" key={item.url}>
      <input type="checkbox" checked={indices.includes(i)} disabled={indices.length===3&&!indices.includes(i)}
        onChange={e=>select(e.target.checked?[...indices,i]:indices.filter(n=>n!==i))}/>
      <Citation item={item}/>
    </label>)}
    <Button type="button" variant="secondary" disabled={!indices.length}
      onClick={()=>{execute({action:"freeze",search:run.id,indices});select([])}}>
      {local?"Freeze selected metadata locally":"Allow one download per selected page"}
    </Button>
  </fieldset>;
}

export function Discovery({scope,version,disabled,attachments,update}:Props) {
  const [params]=useSearchParams();
  const [open,toggle]=useState(params.get("sources")==="open");
  return <details className="discovery panel" open={open} onToggle={e=>toggle(e.currentTarget.open)}>
    <summary>Find sources online or add a public URL</summary>
    {open&&<SourceDesk key={scope} {...{scope,version,disabled,attachments,update}}/>}
  </details>;
}

function SourceDesk({scope,version,disabled,attachments,update}:Props) {
  const path="/api/drafts/"+scope+"/discovery";
  const [params]=useSearchParams();
  const prior=params.get("recheck");
  type Prior={question:string;method:{phrase:string;opposing?:string};previous:string[]};
  const original=useAsync(async()=>prior?request<Prior>(path+"/recheck/"+encodeURIComponent(prior)):null,[path,prior]);
  const history=useAsync(()=>request<{runs:Run[];brave:boolean}>(path),[path]);
  const [provider,choose]=useState("crossref");
  const [query,edit]=useState("");
  const [auto,setAuto]=useState(false);
  const [paid,setPaid]=useState(false);
  const [busy,setBusy]=useState("");
  const [error,setError]=useState("");
  const [ids,select]=useState<string[]>([]);
  const [phrase,setPhrase]=useState("");
  const [opposing,setOpposing]=useState("");
  const navigate=useNavigate();
  const direct=provider==="url", web=provider==="brave";
  const locked=disabled||!!busy||history.loading||!!history.error;
  const send=<T,>(data:Command)=>request<T>(path,{method:"POST",body:JSON.stringify({version,...data})});
  const fail=(e:unknown)=>setError(e instanceof Error?e.message:"Check source history before trying again.");
  async function perform(action:string,grant?:Command) {
    if(locked)return;
    const id=newIdempotencyKey();
    setBusy(grant?id:"local");setError("");setPaid(false);
    try {
      if(grant){
        const run=await send<Run>({action,id,grant,consent:true});
        if(run.error)setError(run.error);
        await history.reload();
      }else if(action==="admit"){
        const draft=await send<Draft>({action,ids});
        try{update(await api.planDraft(scope,{version:draft.version,provisional:true}))}
        catch{update(draft)}
      }else if(action==="dossier"){
        await privateDownload(path,{action,ids,version});
      }else{
        const comparison=prior?{method:original.data?.method,recheck:prior}:{method:{phrase,opposing}};
        const result=await send<{id:string}>({action,ids,...(action==="inspect"?comparison:{})});
        navigate((action==="collective"?"/collective/":"/local/")+result.id);
      }
    }catch(e){fail(e);await history.reload()}
    finally{setBusy("")}
  }
  const execute=(grant:Command)=>void perform("authorize",grant);
  const cancel=(id:string)=>void send({action:"cancel",id}).then(history.reload).catch(fail);
  return <div className="source-desk">
    <p>Only the terms or URL you enter here go online. Leave out private details. Searches never start AI research.</p>
    {prior&&<aside className="change-note">
      <h3>Recheck a saved comparison</h3>
      {original.error&&<p role="alert">The earlier result is unavailable in this draft.</p>}
      {original.data&&<>
        <p>Check “{original.data.method.phrase}”{original.data.method.opposing && <> against “{original.data.method.opposing}”</>} again.
          Select every record to keep, including any replacement. The original stays in your library.</p>
        <details><summary>Previously compared</summary><ul>{original.data.previous.map((n,i)=><li key={i}>{n}</li>)}</ul></details>
      </>}
    </aside>}
    <fieldset disabled={locked}>
      <legend>Where to look</legend>
      <select aria-label="Source service" value={provider} onChange={e=>{
        choose(e.target.value);edit("");setAuto(false);setPaid(false)}}>
        <option value="crossref">Crossref · scholarly metadata</option>
        <option value="brave" disabled={!history.data?.brave}>Brave · general web{!history.data?.brave?" (key required)":""}</option>
        <option value="url">Public HTTPS page</option>
      </select>
      <label className="field">{direct?"Public URL":"Exact search terms"}
        <input value={query} maxLength={direct?2000:300} autoComplete="off"
          placeholder={direct?"https://…":"e.g. urban heat islands"} onChange={e=>{edit(e.target.value);setPaid(false)}}/>
      </label>
      {!direct&&<>
        <p>One search, up to five results. {web?"Results are leads until downloaded.":"Bibliographic records only. No articles or abstracts."}</p>
        <label className="check"><input type="checkbox" checked={auto} onChange={e=>setAuto(e.target.checked)}/>
          {web?"Also download up to three top public pages from different hosts.":
            "Also freeze up to three top records from different publishers locally."}</label>
      </>}
      {web&&<label className="check"><input type="checkbox" checked={paid} onChange={e=>setPaid(e.target.checked)}/>
        I have storage rights and accept my plan’s charge for one Brave search.</label>}
      <p>Each request stops at 1 MB or 12 seconds. No redirects, retries or linked pages.
        {(web||direct)&&" Only request material you may save. Public hosts see your request. HTML, plain text or sandboxed PDF only. Stop at the first failure."}</p>
      <Button type="button" disabled={!query.trim()||(web&&!paid)} onClick={()=>execute(direct?
        {action:"capture",url:query.trim()}:{action:"search",provider,query:query.trim(),auto,...(web?{allow_paid:true}:{})})}>
        {direct?"Allow one download":web&&auto?"Allow search and downloads":"Allow one search"}
      </Button>
    </fieldset>
    {busy&&<p role="status">Working… {busy!=="local"&&<Button type="button" variant="quiet" onClick={()=>cancel(busy)}>Stop after current request</Button>}</p>}
    {(error||history.error)&&<p role="alert">{error||history.error?.message}</p>}
    <div className="button-row"><strong aria-live="polite">{history.data?.runs.length||0} saved actions</strong>
      <Button type="button" size="sm" variant="quiet" onClick={history.reload}>Refresh history</Button></div>
    {history.data?.runs.map(run=><article key={run.id}>
      <h3>{run.grant?.query||run.grant?.action||"Request"} · {run.status}</h3>
      {run.error&&<p>{run.error}</p>}
      {run.status==="uncertain"&&<><p>May have been sent. Refresh before authorizing any repeat.</p>
        <Button type="button" variant="secondary" onClick={()=>cancel(run.id)}>Cancel remaining requests</Button></>}
      {run.excluded>0&&<p>{run.excluded} duplicate or unusable results excluded.</p>}
      {run.status==="complete"&&run.grant?.action==="search"&&!run.leads.length&&<p>No results. Try different terms.</p>}
      {run.leads.length>0&&run.status==="complete"&&<Candidates run={run} locked={locked} execute={execute}/>}
      {run.snapshots.map(s=><section key={s.id}>
        <label className="check"><input type="checkbox" checked={ids.includes(s.id)} disabled={locked}
          onChange={e=>select(e.target.checked?[...ids,s.id]:ids.filter(id=>id!==s.id))}/>
          <Citation item={s}/></label>
        <p>{s.coverage} · {s.retrieved}</p>
        {s.duplicate_of&&<p>Possible duplicate or shared study. Do not count as independent evidence.</p>}
        <details><summary>Read {s.passages.length} passages and inspect hashes</summary>
          {s.passages.map((p,i)=><p key={i} id={s.id+"-"+i}><strong>[{i+1}] </strong>{p}</p>)}
          <p>Original SHA-256 {s.raw_sha256}</p><p>Text SHA-256 {s.sha256}</p>
        </details>
      </section>)}
      <details><summary>Permission and request history</summary>
        <pre>{JSON.stringify({permission:run.grant,attempts:run.attempts},null,2)}</pre></details>
    </article>)}
    {ids.length>0&&<fieldset disabled={locked}>
      <legend>Use {ids.length} selected snapshots</legend>
      <p>Up to five files and 12,000 characters. Text is checked against its frozen digest. This does not establish the claims.</p>
      {!prior&&<><label className="field">Phrase to check locally<input value={phrase} onChange={e=>setPhrase(e.target.value)}/></label>
      <label className="field">Opposing phrase (optional)<input value={opposing} onChange={e=>setOpposing(e.target.value)}/></label></>}
      <div className="button-row">
        <Button type="button" disabled={prior?!original.data:!phrase.trim()} onClick={()=>perform("inspect")}>{prior?"Recheck selected sources":"Compare passages locally"}</Button>
        <Button type="button" variant="secondary" onClick={()=>perform("admit")}>Add to plan ({attachments.length} existing)</Button>
        <Button type="button" variant="secondary" onClick={()=>perform("collective")}>Draft collective with selection only</Button>
      </div>
      <p>Private export includes original responses, URLs and search terms. Crossref responses include unselected records.</p>
      <Button type="button" variant="secondary" onClick={()=>perform("dossier")}>Save private source dossier</Button>
    </fieldset>}
  </div>;
}
