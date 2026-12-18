import { useEffect, useRef, useState } from "react";
import { Link, NavLink, Outlet, useLocation } from "react-router-dom";
import {
  BookOpen, FlaskConical, LockKeyhole, Menu, Plus, Settings, Users,
} from "lucide-react";
import { api } from "../api";
import { useWorkspace } from "../context";
import { useAsync } from "../hooks";
import { classNames, relativeTime } from "../format";
import type { ProjectSummary } from "../types";
import { CommonsMark, Skeleton, StateBadge } from "./ui";
import { Dialog } from "./Dialog";

const navigation = [
  { to: "/library", label: "Library", icon: BookOpen, end: false },
  { to: "/collective", label: "Collective", icon: Users, end: false, tag: "Experimental" },
  { to: "/settings", label: "Settings", icon: Settings, end: false },
];

export function AppShell() {
  const { provider, status } = useWorkspace();
  const location = useLocation();
  const [drawer, setDrawer] = useState(false);
  const projects = useAsync<{ projects: ProjectSummary[] }>(() => api.projects(), [location.pathname]);
  const recent = (projects.data?.projects || []).filter((item) => !item.demo).slice(0, 4);

  const previousPath = useRef(location.pathname);
  useEffect(() => {
    setDrawer(false);
    if (previousPath.current === location.pathname) return;
    previousPath.current = location.pathname;
    const frame = requestAnimationFrame(() => document.getElementById("main")?.focus({preventScroll:true}));
    return () => cancelAnimationFrame(frame);
  }, [location.pathname]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") setDrawer(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const nav = (compact = false) => (
    <nav className="sidebar__nav" aria-label="Primary">
      {navigation.map((item) => (
        <NavLink
          key={item.to}
          to={item.to}
          end={item.end}
          className={({ isActive }) => classNames("nav-item", isActive && "nav-item--active")}
        >
          <item.icon size={18} aria-hidden="true" />
          <span>{item.label}</span>
          {item.tag ? <em className="nav-item__tag">{item.tag}</em> : null}
        </NavLink>
      ))}
      {!compact ? (
        <NavLink to="/projects/demo-sensor-calibration" className="nav-item nav-item--sample">
          <FlaskConical size={18} aria-hidden="true" />
          <span>Sample workspace</span>
        </NavLink>
      ) : null}
    </nav>
  );

  return (
    <div className="app">
      <a className="skip-link" href="#main">Skip to content</a>
      <aside className="sidebar" aria-label="Workspace sidebar">
        <Link to="/" className="wordmark" aria-label="The Commons home">
          <CommonsMark />
          <span>The Commons</span>
        </Link>
        <Link to="/" className="sidebar__new">
          <Plus size={17} aria-hidden="true" /> New research
        </Link>
        {nav()}
        <div className="sidebar__recent">
          <div className="sidebar__recent-head">
            <span>Recent</span>
            <Link to="/library">View all</Link>
          </div>
          {projects.loading ? <Skeleton lines={3} /> : null}
          {recent.map((project) => (
            <Link key={project.id} to={`/projects/${project.id}`} className="recent-item">
              <span className="recent-item__title">{project.title}</span>
              <span className="recent-item__meta">
                <StateBadge state={project.state} />
                <time>{relativeTime(project.updated_at)}</time>
              </span>
            </Link>
          ))}
          {!projects.loading && recent.length === 0 ? (
            <p className="sidebar__empty">Your investigations will appear here.</p>
          ) : null}
        </div>
        <div className="sidebar__footer">
          <Link to="/settings" className="provider-chip" title="Provider settings">
            <span className={classNames("dot", provider?.signed_in_marker ? "dot--ok" : "dot--muted")} />
            <span>
              {provider?.signed_in_marker
                ? "Provider profile present"
                : provider?.executable ? "Provider needs setup" : "Local checks available"}
            </span>
          </Link>
          <span className="sidebar__local"><LockKeyhole size={13} aria-hidden="true" /> Local workspace · v{status?.version || "0.2.0"}</span>
        </div>
      </aside>

      <header className="mobile-bar">
        <Link to="/" className="wordmark wordmark--small">
          <CommonsMark size={24} /><span>The Commons</span>
        </Link>
        <button type="button" className="icon-button" onClick={() => setDrawer(true)} aria-label="Open navigation">
          <Menu size={21} aria-hidden="true" />
        </button>
      </header>

      <Dialog open={drawer} onClose={() => setDrawer(false)} title="Navigation" className="dialog--drawer">
        {nav()}
      </Dialog>

      <main id="main" className="main" tabIndex={-1}>
        <Outlet />
      </main>
    </div>
  );
}
