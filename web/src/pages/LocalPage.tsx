import { suggestColumns } from "../columns";
import { useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { ArrowRight, CheckCircle2, Download, GitBranch, Pause, Table2, X } from "lucide-react";
import { api, request, privateDownload } from "../api";
import { useAsync, useDocumentTitle } from "../hooks";
import { relativeTime } from "../format";
import { Button, Skeleton } from "../components/ui";
import type { Attachment, Draft } from "../types";

export type Material = Attachment & {
  sha256:string; transformed_sha256:string; bytes:number; format:string; parser:string;
  publisher?:string; host?:string; dataset?:string; document?:string; version?:string;
  rows?:string[][]; columns?:string[]; error?:string; study?:string; effective?:string;
};
type Point = {rate:number; rows:number[]; denominator:number; numerator:number};
type Change = {baseline:Point; comparison:Point};
type Rates = Change & {
  groups: (Change & { key:string; weight:number; new_weight:number })[];
  standardized:number; within:number; mix:number; unit:string; reversal:boolean; aggregate_as_standardized:string;
};
type Span = {start:number; end:number; polarity:string; passage:string};
type Summary = {id:string; question:string; state:string; kind:string; updated_at:string; parent?:string; changed?:string[]};
type RecordView = Summary & {
  draft:string;
  version:number; digest:string; sources:Material[]; method:Record<string,string>;
  analysis:{rates?:Rates; receipt:string; conflict?:boolean; lineage?:{status:string; basis:string};
    matches?:{spans:Span[]; opposing:Span[]}[]};
  events:{at:string; action:string; state:string}[];
  check?:{method:string; tolerance:string; wrong_answers_rejected:number[]};
};
const number = (v:number) => Number(v.toPrecision(9)).toString();
const post = <T,>(path:string, data:object) => request<T>(path, {method:"POST",body:JSON.stringify(data)});
const message = (e:unknown) => e instanceof Error ? e.message : "The local operation failed. Reopen the saved record.";

export function LocalList({recent=false, query=""}:{recent?:boolean;query?:string}) {
  const [offset,setOffset] = useState(0);
  const page = useAsync(()=>request<{items:Summary[]; more:boolean}>(`/api/local?q=${encodeURIComponent(query)}&offset=${offset}`), [query,offset]);
  if (page.error) return <p role="alert">Local checks could not load. <button className="text-link" onClick={page.reload}>Retry</button></p>;
  if (!page.data || (!offset && !page.data.items.length)) return null;
  return <section className="local-list" aria-label="Local checks">
    <div className="section-head"><h2>{recent ? "Continue a local check" : "Local checks"}</h2>
      {recent && <Link className="text-link" to="/library">All checks</Link>}</div>
    {page.data.items.slice(0,recent ? 3 : undefined).map(row=>
      <Link className="project-row" to={`/local/${row.id}`} key={row.id}>
        <span className="project-row__main"><strong>{row.question}</strong>
          <span className="muted">{row.kind==="rates" ? "Rates" : "Passages"} · {row.state} · {relativeTime(row.updated_at)}
          {row.parent && " · Branch"}</span></span><ArrowRight aria-hidden="true" size={17}/>
      </Link>)}
    {!recent && <div className="action-line">{offset>0 && <Button variant="quiet" onClick={()=>setOffset(offset-25)}>Previous checks</Button>}
      {page.data.more && <Button variant="quiet" onClick={()=>setOffset(offset+25)}>More checks</Button>}</div>}
  </section>;
}

function Source({file, highlighted=[]}:{file:Material;highlighted?:number[]}) {
  return <div className="material">
    <strong>{file.name}</strong>
    {file.rows && <div className="table-window" tabIndex={0} role="region" aria-label="Frozen input rows">
      <table><thead><tr><th scope="col">Row</th>{file.columns?.map(c=><th scope="col" key={c}>{c}</th>)}</tr></thead>
      <tbody>{file.rows.map((row,i)=><tr key={i} className={highlighted.includes(i+1) ? "marked":""}><th scope="row">{i+1}</th>
        {row.map((v,j)=><td key={j}>{v}</td>)}</tr>)}</tbody></table></div>}
    <details><summary>{file.rows ? "Raw file and hashes" : "Read full input and hashes"}</summary>
      <pre tabIndex={0}>{file.text}</pre>
      <p>{file.bytes} bytes · {file.parser} · Private</p>
      <dl>{(["document","version","publisher","host","study","dataset","effective"] as const).map(k=>
        <div key={k}><dt>{k}</dt><dd>{file[k] || "Unknown"}</dd></div>)}</dl>
      <p>Original SHA-256 <code>{file.sha256}</code></p>
      <p>Parsed SHA-256 <code>{file.transformed_sha256}</code></p>
    </details>
  </div>;
}

const roleNames:Record<string,string> = {group:"Group by", period:"Period", numerator:"Output (numerator)", denominator:"Exposure (denominator)"};

export function LocalMethod({files,draft,disabled}:{files:Material[]; draft:Draft; disabled:boolean}) {
  const navigate = useNavigate();
  const csvFiles = files.flatMap((file,i)=>file.format==="csv" && !file.error ? [i] : []);
  const csv = csvFiles.length > 1 ? -2 : (csvFiles[0] ?? -1);
  const [index,setIndex] = useState(csv);
  const [selection,setSelection] = useState<string[]>([]);
  const [method,setMethod] = useState<Record<string,string>>({});
  const [meta,setMeta] = useState<Record<number,Record<string,string>>>({});
  const [busy,setBusy] = useState(false);
  const [error,setError] = useState("");
  const source = files[index];
  const columns = source?.columns || [];
  const suggestion = source?.rows && suggestColumns(columns,source.rows);
  const dates = Array.from(new Set(source?.rows?.map(row=>row[columns.indexOf(method.period)]).filter(Boolean)));
  const update = (key:string, v:string) => {
    const next = {...method,[key]:v};
    if (key==="period") { delete next.baseline; delete next.comparison; }
    if (key==="numerator" || key==="denominator") next[key+"_unit"]=v;
    setMethod(next);
  };
  const valid = files.flatMap((f,i)=> f.error ? [] : [i]);
  const indices = index>=0 ? [index] : valid.filter(i=>!selection.includes(String(i)));
  async function run(){
    if (disabled || busy || index===-2 || !indices.length) return;
    setError("");setBusy(true);
    try{
      const row = await post<RecordView>(`/api/drafts/${draft.id}/local`,{kind:index<0?"passages":"rates",
        indices, provenance:indices.map(i=>meta[i]||{}), method,version:draft.version});
      navigate("/local/"+row.id);
    } catch(e){setError(message(e))} finally{setBusy(false)}
  }
  const select = (key:string,label:string,values:string[]) =>
    <label key={key}>{label}<select required value={method[key]||""} onChange={e=>update(key,e.target.value)}>
      <option value="">Choose…</option>{values.map(v=><option key={v} value={v}>{v}</option>)}</select></label>;
  return <form className="local-method" onSubmit={e=>{e.preventDefault(); void run()} }>
    <div className="section-head"><h2>Check supplied material</h2><span className="tag">Local only</span></div>
    {files.map((f,i)=>f.error && <p role="alert" key={i}>{f.name} excluded · {f.error}</p>)}
    <label>Method<select value={index} onChange={e=>{setIndex(Number(e.target.value));setMethod({});setError("")}}>
      {csv===-2 && <option value={-2} disabled>Choose the comparison and source…</option>}
      {files.map((f,i)=>f.format==="csv" && !f.error && <option value={i} key={i}>Compare rates · {f.name}</option>)}
      <option value={-1}>Compare passages across files</option>
    </select></label>
    {index===-2 ? <p>Choose one CSV to compare rates or review wording across files.</p> : index>=0 ? <>
      <p className="good"><Table2 size={16} aria-hidden="true"/> {source.rows?.length} of {source.rows?.length} rows included · {files.length-1} other files excluded</p>
      <details><summary>Inspect rows and hashes</summary><Source file={source}/></details>
      <p>Compare total and group rates at the original mix. Confirm columns, periods and units before calculating.</p>
      {suggestion && !Object.values(method).some(Boolean) &&
        <div className="column-suggestion">
          <span><strong>{suggestion.numerator} per {suggestion.denominator}</strong> by {suggestion.group}
            {suggestion.baseline ? " · "+suggestion.baseline+" → "+suggestion.comparison : " · choose periods"}</span>
          <Button type="button" size="sm" variant="secondary" onClick={()=>setMethod(suggestion)}>Use suggested columns</Button>
        </div>}
      <div className="method-grid">
        {Object.entries(roleNames).map(([key,label])=>select(key,label,columns))}
        {select("baseline","Original period",dates)}{select("comparison","Later period",dates)}
        {["numerator","denominator"].map((k,i)=><label key={k}>{i ? "Exposure unit":"Output unit"}
          <input required maxLength={128} value={method[k+"_unit"]||""} onChange={e=>update(k+"_unit",e.target.value)}/></label>)}
      </div>
    </> : <>
      <p>Look for the same wording in context. Opposing passages and possible negation stay visible. No conclusion is automatically verified.</p>
      {valid.map(i=><div key={i}>
        <label className="check"><input type="checkbox" checked={indices.includes(i)} onChange={()=>setSelection(current=>current.includes(String(i)) ? current.filter(n=>n!==String(i)) : [...current,String(i)])}/>Include {files[i].name}</label>
        <Source file={files[i]}/></div>)}
      <label>Exact phrase<input required maxLength={500} value={method.phrase||""} onChange={e=>update("phrase",e.target.value)}/></label>
      <label>Opposing phrase (optional)<input maxLength={500} value={method.opposing||""} onChange={e=>update("opposing",e.target.value)}/></label>
    </>}
    {index!==-2 && <><details><summary>Source provenance and rights</summary>
      <p>Inputs stay private. Unknown sources cannot establish independence.</p>
      {indices.map(i=><fieldset key={i}><legend>{files[i].name}</legend><div className="method-grid">
        {["document","version","publisher","host","study","dataset","effective"].map(k=>
          <label key={k}>{k==="effective" ? "Effective date":k}<input value={meta[i]?.[k]||""} maxLength={128}
            onChange={e=>setMeta({...meta,[i]:{...meta[i],[k]:e.target.value}})}/></label>)}
      </div></fieldset>)}
    </details>
    {error && <p role="alert">{error}</p>}
    <div className={index<0 || method.baseline && method.comparison ? "local-go ready" : "local-go"}><Button type="submit" busy={busy} disabled={disabled || !indices.length}>
      {index>=0?"Calculate rates":"Check passages"} <ArrowRight size={16}/></Button><span className="muted">No AI turns</span></div></>}
  </form>;
}

function Continue({item}:{item:RecordView}){
  const navigate=useNavigate();
  const [question,setQuestion]=useState(item.question);
  const [chosen,setChosen]=useState<Record<number,string>>({});
  const [error,setError]=useState("");
  const [saving,setSaving]=useState(false);
  function differences(original:string,updated:string){
    const before=original.split("\n"), after=updated.split("\n");
    return Array.from({length: Math.max(before.length,after.length)},(_,j)=>
      before[j]!==after[j] && <p key={j}>Line {j+1} · {before[j]??"∅"} → {after[j]??"∅"}</p>);
  }
  async function branch(){
    setSaving(true);
    try{
      const draft = await api.createDraft(question,{parent:item.id, preview_local:true,
        attachments:item.sources.flatMap((s,i)=>i in chosen ? [{name:s.name,text:chosen[i]}] : [])});
      navigate("/new/"+draft.id);
    }catch(e){setError(message(e))}finally{setSaving(false)}
  }
  return <details className="branch" id="continue">
    <summary><GitBranch size={16} aria-hidden="true"/> Change course or correct a source</summary>
    <p>The original remains readable. Only selected material goes into the new draft. All derived rates and claims will need rechecking.</p>
    <label>Next question<textarea value={question} maxLength={4000} onChange={e=>setQuestion(e.target.value)}/></label>
    {item.sources.map((source,i)=><div key={i}>
      <label className="check"><input type="checkbox" checked={i in chosen} onChange={e=>{
        const next={...chosen};if(e.target.checked)next[i]=source.text;else delete next[i];setChosen(next);
      }}/>Reuse {source.name}</label>
      {i in chosen && <><label>Review or correct {source.name}
        <textarea rows={6} value={chosen[i]} onChange={e=>setChosen({...chosen,[i]:e.target.value})}/></label>
        {chosen[i]!==source.text && <div className="change-note"><strong>Source changed</strong>
          {differences(source.text,chosen[i])}
        </div>}</>}
    </div>)}
    {error && <p role="alert">{error}</p>}
    <Button busy={saving} disabled={!question.trim()} onClick={branch}>Review new branch</Button>
  </details>;
}

function Proof({rates,item}:{rates:Rates;item:RecordView}) {
  const [selection,setSelection]=useState(-1);
  const [shown,setShown]=useState(false);
  const last = useRef<HTMLButtonElement|null>(null);
  const panel = useRef<HTMLElement>(null);
  const display = (i:number,b:HTMLButtonElement)=>{
    last.current=b;setSelection(i);setShown(true);
    panel.current?.focus();
  };
  const point = selection<0 ? rates : rates.groups[selection];
  const change = (row:Change)=>`${number(row.baseline.rate)} → ${number(row.comparison.rate)}`;
  const calc = (p:Point)=>`${number(p.numerator)} ÷ ${number(p.denominator)} = ${number(p.rate)}`;
  const units = item.method.numerator_unit + " / " + item.method.denominator_unit;
  const fixed = rates.groups.map(g=>number(g.weight)+" × "+number(g.comparison.rate)).join(" + ");
  const close=()=>{setShown(false);last.current?.focus()};
  return <div className="proof-grid">
    <article>
      <p className="good"><CheckCircle2 size={17} aria-hidden="true"/>{item.check ? "Calculation reproduced" : "Calculated · independent check pending"}</p>
      <h2>{rates.reversal ? "The combined trend reverses within every group" : "Combined and within-group rates"}</h2>
      <p className="finding-lead">The combined rate {rates.baseline.rate===rates.comparison.rate ? "held steady" :
        rates.baseline.rate<rates.comparison.rate ? "rose" : "fell"} from {number(rates.baseline.rate)} to {number(rates.comparison.rate)} {units}.{" "}
        <button className="text-link" onClick={e=>display(-1,e.currentTarget)} aria-label="Inspect combined rate">[1]</button></p>
      <div className="rate-list">{rates.groups.map((row,i)=>
        <button key={row.key} onClick={e=>display(i,e.currentTarget)}>
          <span>{row.key}</span><strong>{change(row)}</strong>
          <span>Rows {row.baseline.rows.join(", ")} → {row.comparison.rows.join(", ")} ↗</span>
        </button>)}</div>
      <h2>What if the mix stayed fixed?</h2>
      <p>At the original shares the later rate is <strong>{number(rates.standardized)} {units}</strong>.{" "}
        <button className="text-link" onClick={e=>display(-2,e.currentTarget)} aria-label="Inspect fixed mix">[2]</button></p>
      <p>Within-group changes contributed {number(rates.within)}. The shift in the mix contributed {number(rates.mix)} at the later rates.</p>
      <p className="formula">{fixed} = {number(rates.standardized)}</p>
      <p className="muted">The combined value of {number(rates.comparison.rate)} {rates.aggregate_as_standardized==="rejected" ?
        "was rejected as the fixed-mix answer." : "coincides with the fixed-mix answer."}</p>
      <h2>Causation remains unresolved</h2>
      <p>Changes in exposure, demand or staffing could explain the difference. Compare matched groups over the same dates, check prior trends and measure actual exposure to the change.</p>
      <details><summary>Competing explanations</summary>
        <p>A pure shift in composition predicts stable rates within each group. A change within groups should persist after fixing the shares. Compare the standardized rate to the original rate, then test against an unaffected comparison group.</p>
      </details>
    </article>
    <aside className={shown?"proof selected":"proof"} ref={panel} tabIndex={-1} aria-label="Evidence inspector" onKeyDown={e=>{if(e.key==="Escape")close()}}>
      <div className="section-head"><span className="eyebrow">Evidence</span>{shown && <Button size="sm" variant="quiet" onClick={close}><X size={16}/> Back to claim</Button>}</div>
      <h2>{selection===-2 ? "Original weights" : selection<0?"Combined rate":rates.groups[selection].key}</h2>
      {selection===-2 ? <p>{fixed} = {number(rates.standardized)}</p> :
        [point.baseline,point.comparison].map((p,i)=><p key={i}>{i ? item.method.comparison : item.method.baseline} · {calc(p)}</p>)}
      <Source file={item.sources[0]} highlighted={[...point.baseline.rows,...point.comparison.rows]}/>
      <details><summary>Calculation receipt and controls</summary>
        {item.check && <p>{item.check.method}. Wrong values rejected at {item.check.tolerance}. Both methods use the same observations.</p>}
        <pre>{JSON.stringify({check:item.check,receipt:JSON.parse(item.analysis.receipt)},null,2)}</pre>
      </details>
    </aside>
  </div>
}

function Passages({item}:{item:RecordView}){
  const a=item.analysis;
  const original=useAsync(async()=>{
    if(!item.sources.some(source=>source.host && source.version))return false;
    try{
      await request("/api/drafts/"+encodeURIComponent(item.draft)+"/discovery/recheck/"+item.id);
      return true;
    }catch{return false}
  },[item.id]);
  return <article>
    <h2>{a.conflict ? "Conflicting evidence · unresolved" : "Inference unresolved"}</h2>
    <p className="finding-lead">{a.matches?.filter(m=>m.spans.length>0).length ?? 0} of {item.sources.length} sources contain “{item.method.phrase}”.</p>
    <nav aria-label="Passage references" className="passage-links">
      {item.sources.map((source,i)=><a key={i} href={"#passage-"+i}>[{i+1}] {source.name}</a>)}
    </nav>
    {original.data&&<Link className="text-link" to={"/new/"+encodeURIComponent(item.draft)+"?sources=open&recheck="+item.id}>
      Recheck with corrected sources
    </Link>}
    <p>Text location cannot establish the claim. Negation flags and opposing phrases need contextual review.</p>
    <p><strong>Source independence · {a.lineage?.status}</strong> {a.lineage?.basis}</p>
    {a.matches?.map((m,i)=><section className="passage" key={i} tabIndex={-1} id={"passage-"+i}>
      <h3>{item.sources[i].name}</h3>
      <p>{[item.sources[i].publisher,item.sources[i].host,item.sources[i].effective,item.sources[i].study].filter(Boolean).join(" · ")}</p>
      {m.spans.length===0 && <p>Phrase missing from this source.</p>}
      {[...m.spans,...m.opposing].map((span,j)=><blockquote key={j}>
        <strong>{j>=m.spans.length ? "Opposing passage" : span.polarity==="negated" ? "Text located · possible negation · unsupported inference" : "Text located"}</strong>
        <p>{span.passage}</p><small>UTF-8 bytes {span.start}–{span.end} (end excluded)</small>
      </blockquote>)}
      <Source file={item.sources[i]}/>
    </section>)}
  </article>;
}

export function LocalPage(){
  const {key=""}=useParams();
  useDocumentTitle("Local findings");
  const result = useAsync(()=>request<RecordView>("/api/local/"+key),[key]);
  const branches = useAsync(()=>request<Array<{id:string;state:string;created:string;recheck:boolean;parent_updated:boolean}>>(
    "/api/local/"+key+"/branches"),[key,result.data?.version]);
  const [error,setError]=useState("");
  const [busy,setBusy]=useState("");
  const [allow,setAllow]=useState(false);
  const [backup,setBackup]=useState(false);
  const [confirmed,setConfirmed]=useState(false);
  const navigate=useNavigate();
  const item=result.data;
  if(result.error) return <div className="page"><p role="alert">{result.error.message}</p><Button onClick={result.reload}>Retry</Button></div>;
  if(!item)return <Skeleton lines={5}/>;
  const path="/api/local/"+key;
  const act=async (action:string)=>{
    setError("");setBusy(action);
    try{
      if(action==="dossier")await privateDownload(path+"/dossier",{allow_raw:true,digest:item.digest});
      else if(action==="remove" && confirmed){
        await request(path,{method:"DELETE",body:JSON.stringify({digest:item.digest,confirm:true})});
        navigate("/library",{replace:true});
      }
      else if(action==="backup")await privateDownload("/api/private-backup",{private:true});
      else result.setData(await post<RecordView>(path,{action,version:item.version,digest:item.digest}));
    }catch(e){setError(message(e))}finally{setBusy("")}
  };
  return <div className="page bench">
    <div className="section-head"><span className="eyebrow">Local investigation · Web off</span>
      <Link className="text-link" to="/library">Library</Link></div>
    <h1>{item.question}</h1>
    {item.parent?.startsWith("local-") && <div className="change-note">
      <Link className="text-link" to={"/local/"+item.parent}>Original findings</Link> · {item.changed?.length ?
      "Source changed. All rates and claims using the old file require rechecking." : "New branch. Recheck the assumptions."}</div>}
    <div className="action-line" role="status">
      <strong>{item.state==="complete" ? "Saved locally" : item.state==="paused" ? "Paused before independent check" :
        item.state==="stopped" ? "Stopped · unchecked" : "Ready for a separate SQL check"}</strong>
      {["calculated","paused"].includes(item.state) && <>
        <Button disabled={!!busy} onClick={()=>act("check")}>{item.state==="paused"?"Resume and check":"Run independent check"}</Button>
        {item.state==="calculated" && <Button disabled={!!busy} variant="secondary" onClick={()=>act("pause")}><Pause size={16}/> Pause</Button>}
        <Button disabled={!!busy} variant="quiet" onClick={()=>act("stop")}>Stop</Button>
      </>}
    </div>
    {error && <p role="alert">{error} <button className="text-link" onClick={result.reload}>Reload saved record</button></p>}
    {item.analysis.rates ? <Proof item={item} rates={item.analysis.rates}/> : <Passages item={item}/>}
    {item.parent && !item.parent.startsWith("local-") && <Link className="text-link"
      to={"/projects/"+encodeURIComponent(item.parent)}>Parent research project</Link>}
    {branches.error && <p role="status">Branch history is unavailable. <button className="text-link" onClick={branches.reload}>Reload history</button></p>}
    {!!branches.data?.length && <section className="change-note"><h2>Later investigations</h2>
      {branches.data.map(row=><p key={row.id}><Link className="text-link" to={"/local/"+row.id}>{row.created} · {row.state}</Link>
        {row.recheck ? " · Different evidence. Recheck conclusions before carrying them over." : " · Same original material"}
        {row.parent_updated && " · Earlier version of this investigation"}</p>)}
    </section>}
    <Continue item={item}/>
    <details><summary>Activity and method</summary>
      {item.events.map((row,i)=><p key={i}>{row.at} · {row.action} · {row.state}</p>)}
      <pre>{JSON.stringify(item.method,null,2)}</pre>
    </details>
    <details><summary><Download size={16} aria-hidden="true"/> Export and backup</summary>
      <p>The redacted brief includes numeric results and row numbers. It omits free text, filenames and group labels.</p>
      <a className="text-link" download href={path+"/brief"}>Download redacted brief</a>
      <label className="check"><input type="checkbox" checked={allow} onChange={e=>setAllow(e.target.checked)}/>I may redistribute the question, original selected files, method, planning receipts and results.</label>
      <Button variant="secondary" disabled={!allow || !!busy} onClick={()=>act("dossier")}>Download replication dossier</Button>
      <label className="check"><input type="checkbox" checked={backup} onChange={e=>setBackup(e.target.checked)}/>I will keep the entire unencrypted workspace private, including drafts and sealed work.</label>
      <Button variant="secondary" disabled={!backup || !!busy} onClick={()=>act("backup")}>Download private backup</Button>
    </details>
    <details><summary>Remove local result</summary>
      <p>Drafts, other investigations, downloads and earlier backups stay separate. Parents referenced by a draft, branch or project cannot be removed.</p>
      <label className="check"><input type="checkbox" checked={confirmed} onChange={e=>setConfirmed(e.target.checked)}/>Delete the result, method and saved source copies for this investigation.</label>
      <Button variant="danger" disabled={!confirmed || !!busy} onClick={()=>act("remove")}>Delete this result</Button>
    </details>
  </div>;
}
