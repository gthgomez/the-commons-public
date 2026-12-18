import { useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
import {
  ArrowRight, CheckCircle2, Clipboard, Database, ExternalLink, KeyRound, LockKeyhole,
  RefreshCw, ShieldCheck, Terminal, WifiOff,
} from "lucide-react";
import { api, ApiError } from "../api";
import { useWorkspace } from "../context";
import { useAsync, useDocumentTitle } from "../hooks";
import { formatDate } from "../format";
import { Button, Callout, Skeleton } from "../components/ui";
import { useToast } from "../components/Toast";
import type { ModelCatalog } from "../types";

function deviceCode(lines: string[]): string | null {
  for (const line of lines) {
    const match = line.match(/\b([A-Z0-9]{4}-[A-Z0-9]{4})\b/);
    if (match) return match[1];
  }
  return null;
}

export function SettingsPage() {
  useDocumentTitle("Settings");
  const { provider, status, refresh } = useWorkspace();
  const { notify } = useToast();
  const diagnostics = useAsync(() => api.diagnostics(), []);
  const [requested,setRequested] = useState(false);
  const catalog = useAsync<ModelCatalog | null>(() => requested ? api.models() : Promise.resolve(null), [requested]);
  const modelOptions = catalog.data?.models || [];
  const effortsFor = (model: string, fallback: string) => {
    const found = modelOptions.find((item) => item.id === model);
    const efforts = found?.efforts || [fallback].filter(Boolean);
    return efforts.includes(fallback) ? efforts : [...efforts, fallback].filter(Boolean);
  };
  const [models, setModels] = useState({
    investigator_model: "", investigator_effort: "low",
    reviewer_model: "", reviewer_effort: "low",
  });
  const [saving, setSaving] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [login, setLogin] = useState<{ id: string; state: string; lines: string[]; signed_in_marker: boolean } | null>(null);
  const [check, setCheck] = useState<string | null>(null);
  const loginTimer = useRef<number | null>(null);

  useEffect(() => {
    if (provider) {
      setModels({
        investigator_model: provider.settings.investigator_model,
        investigator_effort: provider.settings.investigator_effort,
        reviewer_model: provider.settings.reviewer_model,
        reviewer_effort: provider.settings.reviewer_effort,
      });
    }
  }, [provider]);

  useEffect(() => () => {
    if (loginTimer.current) window.clearInterval(loginTimer.current);
  }, []);

  const urls = useMemo(() => {
    const found = new Set<string>();
    for (const line of login?.lines || []) {
      const matches = line.match(/https?:\/\/[^\s)]+/g) || [];
      for (const match of matches) {
        if (match === "https://auth.openai.com/codex/device") found.add(match);
      }
    }
    return Array.from(found).slice(0, 3);
  }, [login?.lines]);
  const code = useMemo(() => deviceCode(login?.lines || []), [login?.lines]);

  async function saveModels() {
    setSaving(true);
    setError(null);
    try {
      await api.saveSettings(models);
      await refresh();
      notify("Provider model settings saved.", "success");
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : "Settings could not be saved.";
      setError(message);
      notify(message, "danger");
    } finally {
      setSaving(false);
    }
  }

  async function createProfile() {
    setBusy("profile");
    setError(null);
    try {
      await api.createProfile();
      await refresh();
      notify("Isolated profile folder created.", "success");
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : "The profile folder could not be created.";
      setError(message);
      notify(message, "danger");
    } finally {
      setBusy(null);
    }
  }

  async function startLogin() {
    setBusy("login");
    setError(null);
    try {
      const result = await api.startLogin();
      setLogin(result);
      if (loginTimer.current) window.clearInterval(loginTimer.current);
      loginTimer.current = window.setInterval(async () => {
        try {
          const current = await api.loginStatus(result.id);
          setLogin(current);
          if (current.state !== "running") {
            if (loginTimer.current) window.clearInterval(loginTimer.current);
            await refresh();
          }
        } catch {
          if (loginTimer.current) window.clearInterval(loginTimer.current);
        }
      }, 1500);
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : "Sign-in could not start.";
      setError(message);
      notify(message, "danger");
    } finally {
      setBusy(null);
    }
  }

  async function checkProvider() {
    setBusy("check");
    setError(null);
    setCheck(null);
    try {
      await api.checkProvider();
      setCheck("Included usage, paid-credit state and the requested model configuration were accepted.");
      await refresh();
      notify("Provider check passed.", "success");
    } catch (caught) {
      const message = caught instanceof ApiError ? caught.message : caught instanceof Error ? caught.message : "Provider check failed.";
      setError(message);
      notify(message, "danger");
    } finally {
      setBusy(null);
    }
  }

  async function logout() {
    try {
      await api.logout();
    } finally {
      window.location.reload();
    }
  }

  if (!provider) {
    return <div className="page page--narrow"><Skeleton lines={7} /></div>;
  }

  return (
    <div className="page page--settings">
      <header className="page-head">
        <div>
          <p className="eyebrow">Local workspace</p>
          <h1>Settings</h1>
          <p className="page-head__lede">Provider connection, local data and diagnostic boundaries.</p>
        </div>
      </header>

      {error ? <Callout tone="danger" title="Something needs attention">{error}</Callout> : null}

      <div className="settings-grid">
        <section className="panel" aria-labelledby="provider-heading">
          <div className="panel__head">
            <h2 id="provider-heading"><KeyRound size={18} aria-hidden="true" /> Research provider</h2>
            <span className="badge badge--caution">
              {provider.signed_in_marker ? "Profile present · check required" : "Sign-in required"}
            </span>
          </div>
          <p className="panel__lede">
            The Commons uses the existing ChatGPT Codex app-server route. It never asks for your password,
            stores an API key, or falls back to paid credits. Credentials stay in the Codex profile you choose.
          </p>
          <ol className="setup-steps">
            <li><strong>Prepare Codex.</strong> {provider.executable ? "Create a separate profile for this workspace." : "Install the official Codex CLI and reopen the app, then create a separate profile."}</li>
            <li><strong>Sign in on your device.</strong> Use a supported ChatGPT account. Never share your device code.</li>
            <li><strong>Check availability.</strong> This contacts the provider to check usage. If it fails, retry after the allowance resets or continue <Link to="/">with local checks</Link>.</li>
          </ol>
          <dl className="meta-grid">
            <div><dt>Codex executable</dt><dd className="mono">{provider.executable || "Not found"}</dd></div>
            <div><dt>Version</dt><dd>{provider.version || "Unknown"}</dd></div>
            <div><dt>Isolated profile</dt><dd className="mono">{provider.codex_home || "Not selected"}</dd></div>
            <div><dt>Profile state</dt><dd>{provider.profile_exists ? "Directory exists" : "Missing"} · {provider.has_config ? "has config" : "no config"}</dd></div>
          </dl>

          <div className="provider-actions">
            <Button variant="secondary" onClick={createProfile} busy={busy === "profile"}>
              Create isolated profile folder
            </Button>
            <Button variant="secondary" onClick={startLogin} busy={busy === "login"} disabled={!provider.profile_exists || login?.state==="running"}>
              <Terminal size={16} aria-hidden="true" /> Sign in with device code
            </Button>
            <Button onClick={checkProvider} busy={busy === "check"} disabled={!provider.profile_exists || !provider.executable}>
              <ShieldCheck size={16} aria-hidden="true" /> Check provider & usage
            </Button>
          </div>

          {check ? <Callout tone="success" title="Provider check passed"><p>{check}</p></Callout> : null}

          {login ? (
            <div className="login-output" role="region" aria-labelledby="login-heading">
              <div className="section-head">
                <h3 id="login-heading">Device sign-in</h3>
                <span className={`badge ${login.state === "exited" ? "badge--supported" : login.state === "failed" ? "badge--danger" : "badge--caution"}`}>
                  {login.state}
                </span>
              </div>
              <p className="field__help">
                Complete the provider-managed sign-in in your browser. Commons does not capture passwords or
                write the sign-in output to disk. You can close this panel; the process continues until it exits.
              </p>
              {code ? (
                <div className="device-code" role="group" aria-label="One-time sign-in code">
                  <span className="field__label">One-time code</span>
                  <div className="device-code__row">
                    <code>{code}</code>
                    <Button variant="quiet" size="sm" onClick={() => {
                      void navigator.clipboard.writeText(code);
                      notify("One-time code copied.", "success");
                    }}>Copy code</Button>
                  </div>
                  <p className="field__help">
                    Enter this code on the provider page. It expires in 15 minutes and is never stored by
                    Commons.
                  </p>
                </div>
              ) : null}
              {urls.length ? (
                <div className="button-row">
                  {urls.map((url) => (
                    <a key={url} className="button button--secondary button--sm" href={url} target="_blank" rel="noreferrer noopener">
                      Open sign-in page <ExternalLink size={14} aria-hidden="true" />
                    </a>
                  ))}
                </div>
              ) : null}
              {!urls.length && login.state==="running" && <p role="status">Waiting for the official device sign-in address. Cancel and retry if it does not appear.</p>}
              {login.state==="failed" && <p role="alert">Device sign-in failed. Check your installation and try again.</p>}
              {login.state === "running" ? (
                <Button variant="quiet" size="sm" onClick={async () => {
                  try { await api.cancelLogin(login.id); setLogin({ ...login, state: "cancelled" }); } catch { /* ignore */ }
                }}>Cancel sign-in</Button>
              ) : null}
              {login.state === "exited" ? (
                <p className="field__help">Process exited. Check the provider and usage before approving a scope.</p>
              ) : null}
            </div>
          ) : null}

          <details className="advanced">
            <summary><RefreshCw size={16} aria-hidden="true" /> Model configuration</summary>
            <p className="field__help">
              Models are discovered from the connected provider. Commons selects a supported model and
              effort automatically; these controls are for advanced experiments only.
            </p>
            <p>Listing models checks the configured Codex account. This uses no research turns.</p>
            <Button variant="secondary" size="sm" disabled={catalog.loading}
              onClick={()=>requested ? catalog.reload() : setRequested(true)}>Check available models</Button>
            {catalog.loading ? <Skeleton lines={2} /> : null}
            {catalog.error ? (
              <p className="field__help">
                Model discovery is unavailable until the provider profile is connected and checked.
                The saved identifiers remain unchanged.
              </p>
            ) : null}
            <div className="field-row">
              <label className="field">
                <span className="field__label">Investigator model</span>
                {modelOptions.length ? (
                  <select
                    value={models.investigator_model}
                    onChange={(event) => {
                      const id = event.target.value;
                      const entry = modelOptions.find((item) => item.id === id);
                      setModels({
                        ...models,
                        investigator_model: id,
                        investigator_effort: entry?.efforts.includes(models.investigator_effort)
                          ? models.investigator_effort : entry?.default_effort || models.investigator_effort,
                      });
                    }}
                  >
                    {!modelOptions.some((item) => item.id === models.investigator_model) ? (
                      <option value={models.investigator_model}>{models.investigator_model} (saved)</option>
                    ) : null}
                    {modelOptions.map((item) => (
                      <option key={item.id} value={item.id}>{item.display_name}</option>
                    ))}
                  </select>
                ) : (
                  <input value={models.investigator_model} onChange={(event) => setModels({ ...models, investigator_model: event.target.value })} />
                )}
              </label>
              <label className="field">
                <span className="field__label">Effort</span>
                <select value={models.investigator_effort}
                  onChange={(event) => setModels({ ...models, investigator_effort: event.target.value })}>
                  {effortsFor(models.investigator_model, models.investigator_effort).map((effort) => (
                    <option key={effort} value={effort}>{effort}</option>
                  ))}
                </select>
              </label>
            </div>
            <div className="field-row">
              <label className="field">
                <span className="field__label">Reviewer model</span>
                {modelOptions.length ? (
                  <select
                    value={models.reviewer_model}
                    onChange={(event) => {
                      const id = event.target.value;
                      const entry = modelOptions.find((item) => item.id === id);
                      setModels({
                        ...models,
                        reviewer_model: id,
                        reviewer_effort: entry?.efforts.includes(models.reviewer_effort)
                          ? models.reviewer_effort : entry?.default_effort || models.reviewer_effort,
                      });
                    }}
                  >
                    {!modelOptions.some((item) => item.id === models.reviewer_model) ? (
                      <option value={models.reviewer_model}>{models.reviewer_model} (saved)</option>
                    ) : null}
                    {modelOptions.map((item) => (
                      <option key={item.id} value={item.id}>{item.display_name}</option>
                    ))}
                  </select>
                ) : (
                  <input value={models.reviewer_model} onChange={(event) => setModels({ ...models, reviewer_model: event.target.value })} />
                )}
              </label>
              <label className="field">
                <span className="field__label">Effort</span>
                <select value={models.reviewer_effort}
                  onChange={(event) => setModels({ ...models, reviewer_effort: event.target.value })}>
                  {effortsFor(models.reviewer_model, models.reviewer_effort).map((effort) => (
                    <option key={effort} value={effort}>{effort}</option>
                  ))}
                </select>
              </label>
            </div>
            <Button variant="secondary" size="sm" onClick={saveModels} busy={saving}>Save model settings</Button>
            <p className="field__help">
              A saved pair must be advertised by the provider. If it is not, Commons resolves a supported
              pair automatically before planning or preflight.
            </p>
          </details>
        </section>

        <section className="panel" aria-labelledby="privacy-heading">
          <div className="panel__head">
            <h2 id="privacy-heading"><LockKeyhole size={18} aria-hidden="true" /> Data and privacy</h2>
          </div>
          <dl className="meta-grid">
            <div><dt>Data directory</dt><dd className="mono">{status?.data_dir}</dd></div>
            <div><dt>Browser connection</dt><dd>{status?.security.loopback_only ? "Loopback only (127.0.0.1)" : "Unknown"}</dd></div>
            <div><dt>Session expires</dt><dd>{status ? formatDate(status.security.session_expires_at) : "—"}</dd></div>
            <div><dt>Telemetry</dt><dd>None</dd></div>
          </dl>
          <ul className="summary-list">
            <li><ShieldCheck size={15} aria-hidden="true" /> No external fonts, images or analytics</li>
            <li><WifiOff size={15} aria-hidden="true" /> No telemetry and no third-party tracking</li>
            <li><Database size={15} aria-hidden="true" /> Research remains in a local SQLite ledger</li>
            <li><LockKeyhole size={15} aria-hidden="true" /> No public or LAN listener</li>
          </ul>
          <p className="field__help">
            Optional discovery sends approved terms or addresses to external services. Closing the browser does not delete research or stop an active run. Use the launcher to stop the
            local host. Project archives can be exported from each investigation.
          </p>
          <div className="button-row">
            <Link className="button button--secondary button--sm" to="/library"><ArrowRight size={15} /> Restore an archive</Link>
            <Button variant="quiet" size="sm" onClick={logout}>Sign out of this browser session</Button>
          </div>
        </section>

        <section className="panel panel--wide" aria-labelledby="diagnostics-heading">
          <div className="panel__head">
            <h2 id="diagnostics-heading"><CheckCircle2 size={18} aria-hidden="true" /> Diagnostics</h2>
            <Button variant="quiet" size="sm" onClick={() => {
              void navigator.clipboard.writeText(JSON.stringify(diagnostics.data, null, 2));
              notify("Redacted diagnostics copied.", "success");
            }}><Clipboard size={15} aria-hidden="true" /> Copy</Button>
          </div>
          <p className="field__help">
            This view excludes credentials and raw provider payloads. The local data directory path is
            included so you can find your own records.
          </p>
          {diagnostics.loading ? <Skeleton lines={6} /> : null}
          {diagnostics.error ? <p className="field-error">{diagnostics.error.message}</p> : null}
          {diagnostics.data ? <pre className="diagnostics" tabIndex={0} aria-label="Redacted diagnostics" role="region">{JSON.stringify(diagnostics.data, null, 2)}</pre> : null}
        </section>
      </div>
    </div>
  );
}
