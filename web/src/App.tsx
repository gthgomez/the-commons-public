import { lazy, Suspense, useEffect, useState } from "react";
import { BrowserRouter, Link, Route, Routes, useLocation, useParams } from "react-router-dom";
import { AlertTriangle, LockKeyhole, RefreshCw } from "lucide-react";
import { api, ApiError, setCsrf } from "./api";
import { WorkspaceProvider } from "./context";
import { AppShell } from "./components/AppShell";
import { ToastProvider } from "./components/Toast";
import { Button, CommonsMark } from "./components/ui";
import { HomePage } from "./pages/HomePage";
import { LocalPage } from "./pages/LocalPage";
import { PlanPage } from "./pages/PlanPage";
import { ScopePage } from "./pages/ScopePage";
import { ProjectPage } from "./pages/ProjectPage";
import { LibraryPage } from "./pages/LibraryPage";
import { CollectivePage } from "./pages/CollectivePage";
import { CollectiveInquiryPage } from "./pages/CollectiveInquiryPage";
import { SettingsPage } from "./pages/SettingsPage";

const Recovery = lazy(() => import("./pages/recovery/Start").catch(() => ({
  default: () => <div className="page" role="alert">
    <h1>Decision recovery could not open</h1>
    <p>Reload this local workspace to use the installed version.</p>
    <Button onClick={() => window.location.reload()}>Reload</Button>
  </div>,
})));

type AuthState = "loading" | "ready" | "expired" | "error";

function ScrollToTop() {
  const location = useLocation();
  useEffect(() => {
    window.scrollTo({ top: 0, behavior: "auto" });
  }, [location.pathname]);
  return null;
}

export function App() {
  const [auth, setAuth] = useState<AuthState>("loading");
  const [message, setMessage] = useState("");

  useEffect(() => {
    const onExpired = () => setAuth("expired");
    window.addEventListener("commons:auth-expired", onExpired);
    return () => window.removeEventListener("commons:auth-expired", onExpired);
  }, []);

  useEffect(() => {
    let cancelled = false;
    async function boot() {
      const hash = window.location.hash;
      const token = hash.startsWith("#bootstrap=") ? hash.slice("#bootstrap=".length) : "";
      if (token) {
        window.history.replaceState(null, "", window.location.pathname + window.location.search);
        try {
          const value = await api.bootstrap(token);
          if (cancelled) return;
          setCsrf(value.csrf);
          setAuth("ready");
          return;
        } catch (caught) {
          if (cancelled) return;
          setMessage(caught instanceof ApiError ? caught.message : "The one-time launch link could not be exchanged.");
          setAuth("expired");
          return;
        }
      }
      try {
        const value = await api.session();
        if (cancelled) return;
        setCsrf(value.csrf);
        setAuth("ready");
      } catch (caught) {
        if (cancelled) return;
        if (caught instanceof ApiError && caught.status === 401) {
          setAuth("expired");
          setMessage("This browser does not have a current local session.");
        } else {
          setAuth("error");
          setMessage(caught instanceof Error ? caught.message : "The local service could not be reached.");
        }
      }
    }
    void boot();
    return () => {
      cancelled = true;
    };
  }, []);

  if (auth === "loading") {
    return (
      <div className="boot">
        <CommonsMark size={44} />
        <p role="status">Opening the local workspace…</p>
      </div>
    );
  }

  if (auth === "expired" || auth === "error") {
    return (
      <div className="boot boot--message">
        <CommonsMark size={44} />
        <h1>{auth === "expired" ? "Open The Commons from the launcher" : "The local service is not reachable"}</h1>
        <p>{message}</p>
        <div className="boot__instructions">
          <p><LockKeyhole size={16} aria-hidden="true" /> The workspace uses a one-time launch link. It is never sent to the server in a URL or written to logs.</p>
          <p>Run <code>commons-gui open</code> in a terminal, or reopen the The Commons desktop shortcut.</p>
        </div>
        <Button variant="secondary" onClick={() => window.location.reload()}>
          <RefreshCw size={16} aria-hidden="true" /> Try again
        </Button>
      </div>
    );
  }

  return (
    <WorkspaceProvider>
      <ToastProvider>
        <BrowserRouter>
          <ScrollToTop />
          <Routes>
            <Route element={<AppShell />}>
              <Route index element={<HomePage />} />
              <Route path="local/:key" element={<LocalRoute />} />
              <Route path="new/:draftId" element={<PlanPageRoute />} />
              <Route path="new/:draftId/protocol" element={<ScopePage />} />
              <Route path="projects/:projectId" element={<ProjectRoute />} />
              <Route path="library" element={<LibraryPage />} />
              <Route path="library/recovery/:id?" element={
                <Suspense fallback={<p role="status">Opening decision recovery…</p>}><Recovery /></Suspense>
              } />
              <Route path="collective" element={<CollectivePage />} />
              <Route path="collective/:inquiryId" element={<CollectiveInquiryRoute />} />
              <Route path="settings" element={<SettingsPage />} />
              <Route path="*" element={<NotFound />} />
            </Route>
          </Routes>
        </BrowserRouter>
      </ToastProvider>
    </WorkspaceProvider>
  );
}

function PlanPageRoute() {
  const { draftId = "" } = useParams();
  return <PlanPage key={draftId} />;
}

function ProjectRoute() {
  const { projectId = "" } = useParams();
  return <ProjectPage key={projectId} />;
}

function CollectiveInquiryRoute() {
  const { inquiryId = "" } = useParams();
  return <CollectiveInquiryPage key={inquiryId} />;
}

function NotFound() {
  return (
    <div className="page page--narrow">
      <div className="empty-state">
        <AlertTriangle size={28} aria-hidden="true" />
        <h1>That page does not exist</h1>
        <p>The local workspace has no record at this address.</p>
        <Link className="button button--secondary button--sm" to="/">Return home</Link>
      </div>
    </div>
  );
}

function LocalRoute() {
  const { key } = useParams();
  return <LocalPage key={key}/>;
}
