import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import {
  ArrowLeft, ArrowRight, BadgeCheck, Check, CircleHelp, Database, FileCheck2,
  LockKeyhole, ShieldCheck, SlidersHorizontal,
} from "lucide-react";
import { api, ApiError } from "../api";
import { useWorkspace } from "../context";
import { useAsync, useDocumentTitle, useDebouncedCallback } from "../hooks";
import { newIdempotencyKey, relativeTime } from "../format";
import { Button, Callout, EvidenceBadge, Skeleton } from "../components/ui";
import { useToast } from "../components/Toast";
import type { Allowance, Draft } from "../types";

interface FormState {
  question: string;
  title: string;
  charterText: string;
  allowance: Allowance;
  workers: Record<string, { model: string; effort: string }>;
}

async function sha256Hex(text: string) {
  const data = new TextEncoder().encode(text);
  const digest = await crypto.subtle.digest("SHA-256", data);
  return Array.from(new Uint8Array(digest)).map((byte) => byte.toString(16).padStart(2, "0")).join("");
}

function preflightActive(value: Record<string, unknown> | null | undefined, digest?: string) {
  if (!value || !digest || value.charter_sha256 !== digest) return false;
  const expiry = Date.parse(String(value.expires_at));
  return Number.isFinite(expiry) && expiry > Date.now();
}

const EXPLORATORY_NOTE = "This is an exploratory investigation. No claim checks are preregistered, so every conclusion remains agent-reported and unverified. Do not present completion as proof.";
const VERIFIED_NOTE = "This project has preregistered claim checks. Address only the registered scope for those claims; the reviewer checks the computation and source independently.";

function syncDefaultCharter(text: string, profile: string, allowance: Allowance) {
  let next = text
    .replace(
      /The hard allowance is \d+ worker turns over at most \d+ reviewed round\(s\)\./,
      `The hard allowance is ${allowance.turns} worker turns over at most ${allowance.rounds} reviewed round(s).`,
    )
    .replace(
      /This investigation is authorized for \d+ worker turns over at most \d+ reviewed round\(s\)\./,
      `This investigation is authorized for ${allowance.turns} worker turns over at most ${allowance.rounds} reviewed round(s).`,
    );
  if (profile === "verified" && next.includes(EXPLORATORY_NOTE)) {
    next = next.replace(EXPLORATORY_NOTE, VERIFIED_NOTE);
  }
  if (profile === "verified" && next.startsWith("# Research brief") && !next.includes(VERIFIED_NOTE)) {
    next = next.replace(/^Evidence mode: reasoned synthesis\..*$/m, "")
      .replace("## Evidence and source scope", "## Evidence and source scope\n" + VERIFIED_NOTE);
  }
  if (profile === "exploratory" && next.includes(VERIFIED_NOTE)) {
    next = next.replace(VERIFIED_NOTE, EXPLORATORY_NOTE);
  }
  return next;
}

function formFromDraft(draft: Draft): FormState {
  return {
    question: draft.question,
    title: draft.title,
    charterText: draft.charter_text,
    allowance: { ...draft.allowance },
    workers: {
      investigator: { ...draft.workers.investigator },
      reviewer: { ...draft.workers.reviewer },
    },
  };
}

export function ScopePage() {
  const { draftId = "" } = useParams();
  const navigate = useNavigate();
  const { provider, refresh } = useWorkspace();
  const { notify } = useToast();
  const [form, setForm] = useState<FormState | null>(null);
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [stale, setStale] = useState(false);
  const [advanced, setAdvanced] = useState(false);
  const [verification, setVerification] = useState(false);
  const [sourceUrl, setSourceUrl] = useState("");
  const [sourceText, setSourceText] = useState("");
  const [claimStatement, setClaimStatement] = useState("");
  const [claimValue, setClaimValue] = useState("");
  const [supportPassage, setSupportPassage] = useState("");
  const [contradictionPassage, setContradictionPassage] = useState("");
  const [negativeControl, setNegativeControl] = useState("");
  const [confirm, setConfirm] = useState({ scope: false, privacy: false, allowance: false, provider: false });
  const [preflight, setPreflight] = useState<Record<string, unknown> | null>(null);
  const [approved, setApproved] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const verificationTrigger = useRef<HTMLButtonElement>(null);
  const verificationSummary = useRef<HTMLDivElement>(null);
  const focusSummaryAfterSave = useRef(false);
  const formRef = useRef<FormState | null>(null);
  const dirtyRef = useRef(false);
  const editEpoch = useRef(0);
  const savedEpoch = useRef(0);
  const savePromise = useRef<Promise<Draft | null> | null>(null);
  const saveQueued = useRef(false);
  const needsSaveAfterFlight = useRef(false);
  const holdAutosave = useRef(false);
  const queueSave = useRef<() => void>(() => undefined);
  formRef.current = form;
  dirtyRef.current = dirty;

  const draft = useAsync<Draft>(() => api.draft(draftId), [draftId]);
  useDocumentTitle(draft.data ? "Review scope" : "Research scope");

  useEffect(() => {
    if (draft.data && !form) {
      setForm(formFromDraft(draft.data));
      setPreflight(draft.data.preflight);
      setApproved(Boolean(draft.data.approved));
    }
  }, [draft.data, form]);

  const update = (patch: Partial<FormState>) => {
    editEpoch.current += 1;
    setForm((current) => (current ? { ...current, ...patch } : current));
    setDirty(true);
    setApproved(false);
    setNotice(null);
    setConfirm((current) => ({ ...current, scope: false, privacy: false, allowance: false, provider: false }));
    setPreflight((current) => (current ? null : current));
  };

  const closeVerification = () => {
    setVerification(false);
    window.setTimeout(() => verificationTrigger.current?.focus(), 0);
  };

  useEffect(() => {
    if (verification || !focusSummaryAfterSave.current || draft.data?.profile !== "verified") return;
    focusSummaryAfterSave.current = false;
    verificationSummary.current?.focus();
  }, [verification, draft.data?.profile]);

  const updateAllowance = (patch: Partial<Allowance>) => {
    if (!form) return;
    const allowance = { ...form.allowance, ...patch };
    update({
      allowance,
      charterText: syncDefaultCharter(form.charterText, draft.data?.profile || "exploratory", allowance),
    });
  };

  async function persist(baseOverride?: Draft, formOverride?: FormState): Promise<Draft | null> {
    if (savePromise.current) {
      saveQueued.current = true;
      return savePromise.current;
    }
    const current = formOverride ?? formRef.current;
    const base = baseOverride ?? draft.data;
    if (!current || !base || stale) return null;
    const epoch = editEpoch.current;
    setSaving(true);
    const pending = (async () => {
      try {
        const updated = await api.patchDraft(base.id, {
          version: base.version,
          question: current.question,
          title: current.title,
          charter_text: current.charterText,
          allowance: current.allowance,
          workers: current.workers,
        });
        draft.setData(updated);
        savedEpoch.current = epoch;
        setApproved(false);
        setPreflight(null);
        if (editEpoch.current === epoch) {
          if (current.charterText !== updated.charter_text) {
            formRef.current = formFromDraft(updated);
            setForm(formRef.current);
          }
          setDirty(false);
        } else {
          // A newer edit landed while this save was in flight. Keep the local form as
          // the source of truth and save it again against the returned version.
          needsSaveAfterFlight.current = true;
          setDirty(true);
        }
        return updated;
      } catch (caught) {
        if (caught instanceof ApiError && caught.code === "STALE_VERSION") {
          setStale(true);
          setError("This draft changed in another window. Reload it before continuing.");
        } else {
          setError(caught instanceof Error ? caught.message : "The draft could not be saved.");
        }
        return null;
      } finally {
        setSaving(false);
        savePromise.current = null;
        if (saveQueued.current || needsSaveAfterFlight.current) {
          saveQueued.current = false;
          queueSave.current();
        }
      }
    })();
    savePromise.current = pending;
    return pending;
  }

  const save = useDebouncedCallback(() => {
    if (holdAutosave.current) {
      saveQueued.current = true;
      return;
    }
    if (dirtyRef.current || needsSaveAfterFlight.current) {
      needsSaveAfterFlight.current = false;
      void persist();
    }
  }, 800);
  queueSave.current = () => {
    if (dirtyRef.current || needsSaveAfterFlight.current) void save();
  };
  const flushSave = () => {
    if (saveQueued.current || needsSaveAfterFlight.current) {
      saveQueued.current = false;
      void save();
    }
  };

  useEffect(() => {
    if (dirty) void save();
    return () => undefined;
  }, [dirty, form, save]);

  useEffect(() => {
    const warn = (event: BeforeUnloadEvent) => {
      if (!dirtyRef.current) return;
      event.preventDefault();
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, []);

  const preflightFresh = Boolean(
    preflight && draft.data && preflightActive(preflight, draft.data.suggested_charter_sha256),
  );
  const preflightExpired = Boolean(
    preflight && draft.data && preflight.charter_sha256 === draft.data.suggested_charter_sha256
    && !preflightFresh,
  );
  const [, setClock] = useState(0);
  useEffect(() => {
    if (!preflight?.expires_at) return;
    const expiry = Date.parse(String(preflight.expires_at));
    if (!Number.isFinite(expiry) || expiry <= Date.now()) return;
    const timer = window.setTimeout(() => setClock((value) => value + 1), expiry - Date.now() + 50);
    return () => window.clearTimeout(timer);
  }, [preflight]);
  const allConfirmed = Object.values(confirm).every(Boolean);
  const canApprove = Boolean(preflightFresh && allConfirmed && !dirty && !saving && !stale);
  const canStart = Boolean(approved && preflightFresh && !dirty && !stale);

  async function saveNow() {
    save.cancel();
    const inFlight = savePromise.current;
    if (!inFlight) return persist();
    const updated = await inFlight;
    if (!updated) return null;
    return persist(updated);
  }

  async function checkProvider() {
    setBusy("preflight");
    setError(null);
    setNotice(null);
    try {
      const saved = await saveNow();
      if (!saved) return;
      const settledEpoch = savedEpoch.current;
      holdAutosave.current = true;
      let result: Awaited<ReturnType<typeof api.preflightDraft>>;
      try {
        result = await api.preflightDraft(saved.id);
      } finally {
        holdAutosave.current = false;
      }
      if (editEpoch.current !== settledEpoch || savedEpoch.current !== settledEpoch) {
        // The preflight describes the version that was saved before the request.
        // The form has moved on, so adopt the server's version bump but never show
        // the result as valid for the edited scope.
        setPreflight(null);
        setApproved(false);
        if (draft.data) draft.setData({ ...draft.data, preflight: null, version: saved.version + 1 });
        setNotice("The form changed during the check. Check again before approving.");
        return;
      }
      setPreflight(result);
      draft.setData({ ...saved, preflight: result as Draft["preflight"], version: saved.version + 1 });
      setApproved(false);
      notify("Provider and included usage checked. Review the confirmations.", "success");
      await refresh();
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : "Provider preflight failed.";
      setError(message);
      notify(message, "danger");
    } finally {
      setBusy(null);
      flushSave();
    }
  }

  async function approve() {
    if (!draft.data) return;
    setBusy("approve");
    setError(null);
    setNotice(null);
    try {
      const epoch = editEpoch.current;
      const settled = savedEpoch.current;
      const saved = epoch !== settled ? await saveNow() : draft.data;
      if (!saved) return;
      if (editEpoch.current !== epoch || savedEpoch.current !== epoch) {
        setNotice("The form changed while it was being saved. Review the current scope and approve again.");
        return;
      }
      const updated = await api.approveDraft(saved.id, saved.version);
      draft.setData(updated);
      if (editEpoch.current !== epoch) {
        setApproved(false);
        setNotice("The scope changed after the approval request. Approve the current scope again.");
        return;
      }
      setApproved(true);
      notify("Scope approved. Starting will dispatch the investigation.", "success");
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : "Approval failed.";
      setError(message);
      notify(message, "danger");
    } finally {
      setBusy(null);
      flushSave();
    }
  }

  async function start() {
    if (!draft.data) return;
    if (editEpoch.current !== savedEpoch.current) {
      setError("The form has edits that are not saved yet. Wait for the save, then start.");
      return;
    }
    setBusy("start");
    setError(null);
    setNotice(null);
    let projectId: string | null = null;
    try {
      if (editEpoch.current !== savedEpoch.current) {
        setNotice("The scope changed. Review it and approve again before starting.");
        return;
      }
      const project = await api.startDraft(draft.data.id, draft.data.version);
      projectId = project.id;
      try {
        await api.startRun(project.id, newIdempotencyKey());
      } catch (caught) {
        if (!(caught instanceof ApiError && caught.code === "ALREADY_RUNNING")) throw caught;
      }
      navigate(`/projects/${project.id}`);
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : "The investigation could not start.";
      setError(message);
      notify(message, "danger");
      if (projectId) navigate(`/projects/${projectId}`);
    } finally {
      setBusy(null);
    }
  }

  async function addVerification() {
    if (!form || !draft.data) return;
    setError(null);
    if (!/^https:\/\//i.test(sourceUrl)) {
      setError("The source location must be an https:// URL (it is a provenance label, not fetched automatically).");
      return;
    }
    if (!sourceText.trim() || !claimStatement.trim() || !claimValue.trim() || !supportPassage.trim()) {
      setError("Enter the source text, claim statement, expected value and supporting passage.");
      return;
    }
    if (!sourceText.includes(supportPassage)) {
      setError("The supporting passage must appear exactly in the source text.");
      return;
    }
    if (!claimStatement.trim().includes(claimValue.trim())) {
      setError("The claim statement must contain the expected value so the investigator can assert it exactly.");
      return;
    }
    if (contradictionPassage && sourceText.includes(contradictionPassage)) {
      setError("A contradiction passage must be absent from the source for a supported claim.");
      return;
    }
    if (contradictionPassage && contradictionPassage === supportPassage) {
      setError("Choose a contradiction passage distinct from the supporting passage.");
      return;
    }
    if (!negativeControl.trim() || negativeControl === claimValue) {
      setError("Enter a different negative-control value.");
      return;
    }
    const startEpoch = editEpoch.current;
    try {
      const saved = await saveNow();
      if (!saved) return;
      const digest = await sha256Hex(sourceText);
      const source = {
        id: "source-1",
        urls: [sourceUrl],
        sha256: digest,
        text: sourceText,
      };
      const qualification = {
        schema: "commons-qualification-policy/1",
        claims: [{
          id: "claim-1",
          statement: claimStatement.trim(),
          source: "source-1",
          method: {
            kind: "exact-text",
            value: claimValue.trim(),
            support: supportPassage,
            contradiction: contradictionPassage || null,
          },
          negative_control: negativeControl.trim(),
        }],
      };
      holdAutosave.current = true;
      let updated: Draft;
      try {
        updated = await api.patchDraft(saved.id, {
          version: saved.version,
          profile: "verified",
          charter_text: syncDefaultCharter(saved.charter_text, "verified", saved.allowance),
          sources: [source],
          qualification,
        });
      } finally {
        holdAutosave.current = false;
      }
      saveQueued.current = false;
      draft.setData(updated);
      setApproved(false);
      setPreflight(null);
      setConfirm({ scope: false, privacy: false, allowance: false, provider: false });
      if (editEpoch.current === startEpoch) {
        setForm(formFromDraft(updated));
        setDirty(false);
        focusSummaryAfterSave.current = true;
        closeVerification();
        notify("Claim and check added. They are verified only after the investigation and independent review.", "success");
        return;
      }
      // The user edited the form while the claim request was in flight. The claim is
      // already on the server, so keep the local fields, adopt the server's identity
      // for it, and save the current form against the new version so the charter is
      // regenerated with the claim.
      const local = formRef.current;
      if (!local) return;
      const merged: FormState = {
        ...local,
        charterText: syncDefaultCharter(local.charterText, updated.profile, local.allowance),
      };
      setForm(merged);
      setDirty(true);
      focusSummaryAfterSave.current = true;
      closeVerification();
      const followEpoch = editEpoch.current;
      const resaved = await persist(updated, merged);
      if (resaved && editEpoch.current === followEpoch) {
        setForm(formFromDraft(resaved));
        setDirty(false);
        notify("Claim and check added and your latest edits saved.", "success");
      } else if (resaved) {
        setNotice("The claim and check were added. Your newest edits are still saving; keep this page open until they finish.");
      } else {
        setError("The claim and check were added, but saving your newer edits failed. Retry the save; the claim will not be added twice.");
      }
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "The verification scope could not be added.");
    } finally {
      flushSave();
    }
  }

  if (draft.loading) {
    return <div className="page page--narrow"><Skeleton lines={8} /></div>;
  }
  if (draft.error || !draft.data || !form) {
    return (
      <div className="page page--narrow">
        <Callout tone="danger" title="This draft could not be opened">
          {draft.error instanceof ApiError ? draft.error.message : "The draft may have been removed."}
        </Callout>
        <Link to="/" className="text-link"><ArrowLeft size={15} /> Back to new research</Link>
      </div>
    );
  }

  return (
    <div className="page page--scope">
      <div className="scope-head">
        <Link to="/" className="text-link"><ArrowLeft size={15} aria-hidden="true" /> New research</Link>
        <div className="scope-head__row">
          <div>
            <p className="eyebrow">Review before running</p>
            <h1>{form.title || "Shape the investigation"}</h1>
          </div>
          <div className="scope-head__status">
            {saving ? <span className="muted">Saving…</span> : dirty ? <span className="muted">Unsaved changes</span> : <span className="muted">Saved {relativeTime(draft.data.updated_at)}</span>}
            {approved ? <span className="badge badge--accent">Scope approved</span> : null}
          </div>
        </div>
      </div>

      {stale ? (
        <Callout tone="danger" title="This draft is out of date" action={<Button variant="secondary" size="sm" onClick={() => window.location.reload()}>Reload</Button>}>
          It changed in another window. Reload before editing further; nothing was overwritten.
        </Callout>
      ) : null}
      {error ? <Callout tone="danger" title="Something needs attention">{error}</Callout> : null}
      {notice ? <p className="banner banner--caution" role="status">{notice}</p> : null}

      <div className="scope-grid">
        <div className="scope-main">
          <section className="panel" aria-labelledby="question-heading">
            <div className="panel__head">
              <h2 id="question-heading">1. The question</h2>
              <span className="muted">Editable</span>
            </div>
            <label className="field">
              <span className="field__label">Research question</span>
              <textarea
                rows={3} maxLength={4000} value={form.question}
                onChange={(event) => update({ question: event.target.value })}
              />
            </label>
            <label className="field">
              <span className="field__label">Working title</span>
              <input
                type="text" maxLength={200} value={form.title}
                onChange={(event) => update({ title: event.target.value })}
              />
            </label>
          </section>

          <section className="panel" aria-labelledby="charter-heading">
            <div className="panel__head">
              <h2 id="charter-heading">2. Research plan</h2>
              <span className="muted">Frozen when approved</span>
            </div>
            <p className="panel__lede">
              Review all instructions and referenced files. You can edit this brief. The approved text is
              frozen into the project ledger.
            </p>
            <label className="field">
              <span className="field__label">Charter</span>
              <textarea
                rows={9} maxLength={12000} value={form.charterText}
                onChange={(event) => update({ charterText: event.target.value })}
              />
              <span className="field__help">
                {form.charterText.length}/12,000 characters. The hard cap in section 4 is enforced by the
                server; keep any allowance sentence consistent with it.
              </span>
            </label>
          </section>

          <section className="panel" aria-labelledby="evidence-heading">
            <div className="panel__head">
              <h2 id="evidence-heading">3. Evidence and verification</h2>
              <span className="muted">{draft.data.profile === "verified" ? "Registered checks" : "Exploratory"}</span>
            </div>
            {draft.data.profile === "verified" ? (
              <div className="verification-summary" ref={verificationSummary} tabIndex={-1} aria-label="Registered claim summary">
                <span className="badge badge--unknown">Preregistered check</span>
                <p>
                  This scope carries a preregistered exact-text check and a negative control. The
                  investigator must bind its assertion to the registered claim; a separate review must
                  quote the source. Completion still does not imply truth outside the registered scope.
                </p>
              </div>
            ) : (
              <div className="verification-summary verification-summary--exploratory">
                <EvidenceBadge disposition="exploratory" />
                <p>
                  No claim checks are preregistered. Treat the report as <strong>unverified</strong>.
                  Add one exact-text claim now if you want a scoped, reproducible check.
                </p>
              </div>
            )}
            {draft.data.profile === "exploratory" ? (
              verification ? (
                <div className="verification-form">
                  <label className="field">
                    <span className="field__label">Source URL (provenance label)</span>
                    <input type="url" placeholder="https://..." value={sourceUrl} onChange={(event) => setSourceUrl(event.target.value)} />
                    <span className="field__help">
                      Paste the page you copied the text from. This URL is only a label. A check tests the pinned text and leaves the current page unexamined.
                    </span>
                  </label>
                  <label className="field">
                    <span className="field__label">Source text</span>
                    <textarea rows={6} value={sourceText} onChange={(event) => setSourceText(event.target.value)} />
                  </label>
                  <label className="field">
                    <span className="field__label">Claim statement</span>
                    <input value={claimStatement} onChange={(event) => setClaimStatement(event.target.value)} />
                  </label>
                  <div className="field-row">
                    <label className="field">
                      <span className="field__label">Expected value (must appear above)</span>
                      <input value={claimValue} onChange={(event) => setClaimValue(event.target.value)} />
                    </label>
                    <label className="field">
                      <span className="field__label">Negative control</span>
                      <input value={negativeControl} onChange={(event) => setNegativeControl(event.target.value)} />
                      <span className="field__help">A different value the registered check must reject.</span>
                    </label>
                  </div>
                  <label className="field">
                    <span className="field__label">Supporting passage (must appear exactly)</span>
                    <textarea rows={2} value={supportPassage} onChange={(event) => setSupportPassage(event.target.value)} />
                  </label>
                  <label className="field">
                    <span className="field__label">Contradiction passage (optional, must be absent)</span>
                    <textarea rows={2} value={contradictionPassage} onChange={(event) => setContradictionPassage(event.target.value)} />
                  </label>
                  <div className="button-row">
                    <Button variant="secondary" onClick={addVerification}>Add claim and check</Button>
                    <Button variant="quiet" onClick={closeVerification}>Cancel</Button>
                  </div>
                </div>
              ) : (
                <Button ref={verificationTrigger} variant="secondary" onClick={() => setVerification(true)}>
                  <FileCheck2 size={16} aria-hidden="true" /> Add a claim with a check
                </Button>
              )
            ) : null}
            <p className="field__help">
              Retrieved or pasted text is treated as untrusted data. It cannot change permissions, limits
              or the provider.
            </p>
          </section>

          <section className="panel" aria-labelledby="limits-heading">
            <div className="panel__head">
              <h2 id="limits-heading">4. Work limits</h2>
              <span className="muted">Hard dispatch caps</span>
            </div>
            <div className="field-row">
              <label className="field">
                <span className="field__label">Worker turns</span>
                <input
                  type="number" min={3} max={20} value={form.allowance.turns}
                  onChange={(event) => updateAllowance({ turns: Number(event.target.value) })}
                />
                <span className="field__help">Durable reservations, including failed or uncertain attempts.</span>
              </label>
              <label className="field">
                <span className="field__label">Reviewed rounds</span>
                <input
                  type="number" min={1} max={6} value={form.allowance.rounds}
                  onChange={(event) => updateAllowance({ rounds: Number(event.target.value) })}
                />
                <span className="field__help">Each round pairs one investigation with one independent review.</span>
              </label>
            </div>
            <Callout tone="caution" title="A turn is not a dollar cap">
              A reservation can cover several provider operations inside one Codex turn. Cost and token
              use may remain unknown. Use provider-side limits for monetary control.
            </Callout>
            <details className="advanced" open={advanced} onToggle={(event) => setAdvanced((event.target as HTMLDetailsElement).open)}>
              <summary><SlidersHorizontal size={16} aria-hidden="true" /> Advanced model settings</summary>
              <div className="field-row">
                <label className="field">
                  <span className="field__label">Investigator model</span>
                  <input value={form.workers.investigator.model}
                    onChange={(event) => update({ workers: { ...form.workers, investigator: { ...form.workers.investigator, model: event.target.value } } })} />
                </label>
                <label className="field">
                  <span className="field__label">Effort</span>
                  <input value={form.workers.investigator.effort}
                    onChange={(event) => update({ workers: { ...form.workers, investigator: { ...form.workers.investigator, effort: event.target.value } } })} />
                </label>
              </div>
              <div className="field-row">
                <label className="field">
                  <span className="field__label">Reviewer model</span>
                  <input value={form.workers.reviewer.model}
                    onChange={(event) => update({ workers: { ...form.workers, reviewer: { ...form.workers.reviewer, model: event.target.value } } })} />
                </label>
                <label className="field">
                  <span className="field__label">Effort</span>
                  <input value={form.workers.reviewer.effort}
                    onChange={(event) => update({ workers: { ...form.workers, reviewer: { ...form.workers.reviewer, effort: event.target.value } } })} />
                </label>
              </div>
            </details>
          </section>

          <section className="panel" aria-labelledby="authorize-heading">
            <div className="panel__head">
              <h2 id="authorize-heading">5. Check and authorize</h2>
              <span className="muted">Server-validated</span>
            </div>
            <div className={`preflight-card ${preflightFresh ? "preflight-card--ok" : ""}`}>
              <div>
                <strong>
                  {preflightFresh ? "Provider and included usage checked"
                    : preflightExpired ? "Provider check expired" : "Provider not checked yet"}
                </strong>
                <p>
                  {preflightFresh
                    ? `Valid for this exact charter until ${new Date(String(preflight?.expires_at)).toLocaleTimeString()}.`
                    : preflightExpired
                      ? "The 15-minute check expired. Check again before approving this scope."
                      : "Preflight reads account type, included usage and model availability. It starts no model turn."}
                </p>
              </div>
              <Button variant="secondary" size="sm" onClick={checkProvider} busy={busy === "preflight"}>
                {preflightFresh ? "Check again" : "Check provider & usage"}
              </Button>
            </div>
            {!provider?.executable || !provider?.codex_home ? (
              <Callout tone="caution" title="Provider setup is incomplete" action={<Link className="text-link" to="/settings">Open settings <ArrowRight size={15} /></Link>}>
                Choose an isolated Codex profile and sign in with your existing account. Commons never asks
                for your password or stores an API key.
              </Callout>
            ) : null}
            <details>
              <summary>Inspect material and registered checks sent with this brief</summary>
              <p>Codex receives the full supplied text and relevant prior assignments. The provider may retain that history.</p>
              <pre tabIndex={0}>{JSON.stringify({files:draft.data.attachments, sources:draft.data.sources, checks:draft.data.qualification},null,2)}</pre>
            </details>
            <fieldset className="confirmations">
              <legend>Before approving</legend>
              {([
                ["scope", "I reviewed the question, charter and registered evidence."],
                ["privacy", "I understand the question and registered evidence will be sent to the configured provider."],
                ["allowance", "I understand the cap is worker turns, not a dollar or token guarantee."],
                ["provider", "I authorize this project to use my existing provider sign-in."],
              ] as const).map(([key, label]) => (
                <label key={key} className="check">
                  <input
                    type="checkbox" checked={confirm[key]}
                    onChange={(event) => {
                      setConfirm((current) => ({ ...current, [key]: event.target.checked }));
                      setApproved(false);
                    }}
                  />
                  <span>{label}</span>
                </label>
              ))}
            </fieldset>
            <div className="button-row button-row--end">
              <Button variant="secondary" onClick={approve} disabled={!canApprove} busy={busy === "approve"}>
                <Check size={16} aria-hidden="true" /> Approve this scope
              </Button>
              <Button onClick={start} disabled={!canStart} busy={busy === "start"}>
                Start investigation <ArrowRight size={16} aria-hidden="true" />
              </Button>
            </div>
            {!canStart ? (
              <p className="field__help">
                Approve the current, preflighted scope to enable start. Edits invalidate the approval.
              </p>
            ) : null}
          </section>
        </div>

        <aside className="scope-aside" aria-label="Scope summary">
          <div className="summary-card">
            <h2>What will be sent</h2>
            <ul className="summary-list">
              <li>The question and research plan</li>
              <li>
                {draft.data.profile === "verified"
                  ? "The registered claim, pinned source text and check"
                  : "No claim check; this is exploratory"}
              </li>
              <li>{form.workers.investigator.model} at {form.workers.investigator.effort} for the investigator</li>
              <li>{form.workers.reviewer.model} at {form.workers.reviewer.effort} for the independent review</li>
            </ul>
            <p className="field__help">
              The configured provider receives this material. It is not posted publicly or sent anywhere else.
              A resumed project also includes its own prior accepted dispositions, without the registered
              check passages.
            </p>
          </div>
          <div className="summary-card">
            <h2>What will happen</h2>
            <ol className="steps">
              <li><span>1</span><div><strong>Preflight</strong><p>Check included usage, model and isolation. No turn starts.</p></div></li>
              <li><span>2</span><div><strong>Agenda</strong><p>A fresh worker proposes a testable agenda from the frozen charter.</p></div></li>
              <li><span>3</span><div><strong>Investigate</strong><p>One worker records methods, findings, limitations and negative results.</p></div></li>
              <li><span>4</span><div><strong>Independent review</strong><p>A separate worker checks registered claims and can record severe failures.</p></div></li>
              <li><span>5</span><div><strong>Report</strong><p>Findings and receipts are retained, even if they are unverified or contradictory.</p></div></li>
            </ol>
          </div>
          <div className="summary-card">
            <h2>Data and privacy</h2>
            <ul className="summary-list">
              <li><LockKeyhole size={15} aria-hidden="true" /> Local-only browser session</li>
              <li><ShieldCheck size={15} aria-hidden="true" /> No telemetry or external assets</li>
              <li><Database size={15} aria-hidden="true" /> Project record stays in your data directory</li>
            </ul>
            <p className="field__help">
              The provider receives the charter and frozen evidence. Retrieval is limited to the
              registered source list.
            </p>
          </div>
          <div className="summary-card summary-card--quiet">
            <h2>Need a concrete example?</h2>
            <p>A complete sample shows claim-level evidence and a rejected negative control.</p>
            <Link to="/projects/demo-sensor-calibration" className="text-link">Inspect the sample</Link>
          </div>
          <p className="scope-aside__meta">
            Draft {draft.data.id} · v{draft.data.version} · {draft.data.mode}
          </p>
          <CircleHelp size={14} aria-hidden="true" />
        </aside>
      </div>
    </div>
  );
}
