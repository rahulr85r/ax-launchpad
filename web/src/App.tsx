// SPDX-FileCopyrightText: 2026 Rahul R
// SPDX-License-Identifier: Apache-2.0

import { useCallback, useEffect, useState } from "react";
import { HashRouter, NavLink, Route, Routes, useLocation } from "react-router-dom";
import {
  apiGet,
  captureTokenFromUrl,
  forgetSetupCode,
  getToken,
  initTabSession,
  onUnauthorized,
  pendingSetupCode,
  requestTokenFromOtherTabs,
  setToken,
  signOutEverywhere,
  type Me,
} from "./api";
import { AuthContext, SETTINGS_CHANGED, useApi } from "./hooks";
import { Loading } from "./components/ui";
import Dashboard from "./pages/Dashboard";
import Guide from "./pages/Guide";
import Targets from "./pages/Targets";
import Suites from "./pages/Suites";
import SuiteDetail from "./pages/SuiteDetail";
import Runs from "./pages/Runs";
import RunDetail from "./pages/RunDetail";
import JobDetail from "./pages/JobDetail";
import Schedules from "./pages/Schedules";
import Agents from "./pages/Agents";
import Packs from "./pages/Packs";
import Settings from "./pages/Settings";
import Audit from "./pages/Audit";
import NotFound from "./pages/NotFound";
import ServerSetup from "./pages/ServerSetup";
import Welcome from "./pages/Welcome";

function Login({ onLogin, message }: { onLogin: (t: string) => void; message: string | null }) {
  const [value, setValue] = useState("");
  return (
    <main className="login" id="main">
      <div className="login-card">
        <h1>AX Launchpad</h1>
        <p className="muted">Test how AI agents see, understand and complete tasks on your site.</p>
        {message && (
          <div className="alert alert-warn" role="alert">
            {message}
          </div>
        )}
        <form
          onSubmit={(e) => {
            e.preventDefault();
            if (value.trim()) onLogin(value.trim());
          }}
        >
          <label htmlFor="token">API token</label>
          <input
            id="token"
            type="password"
            autoComplete="off"
            value={value}
            onChange={(e) => setValue(e.target.value)}
            placeholder="axl_…"
            required
          />
          <p className="hint">
            The easiest way in is the sign-in link an admin made for you: open it and you're signed in. Admins make sign-in links
            under Server setup, Your team. You can also paste the token from a link here.
          </p>
          <p className="hint">
            You stay signed in for this browser session: tabs you open from here reuse the sign-in while a signed-in tab is
            open. The token is never saved to disk, and signing out signs out every tab.
          </p>
          <button type="submit" className="btn btn-primary">
            Sign in
          </button>
        </form>
      </div>
    </main>
  );
}

const NAV: { section: string; items: { to: string; label: string; end?: boolean }[] }[] = [
  {
    section: "Overview",
    items: [
      { to: "/", label: "Dashboard", end: true },
      { to: "/guide", label: "Guided setup" },
    ],
  },
  {
    section: "Testing",
    items: [
      { to: "/suites", label: "Suites" },
      { to: "/runs", label: "Runs" },
      { to: "/schedules", label: "Schedules" },
    ],
  },
  {
    section: "Setup",
    items: [
      { to: "/targets", label: "Targets" },
      { to: "/packs", label: "Industry packs" },
      { to: "/agents", label: "Agents" },
    ],
  },
  {
    section: "Admin",
    items: [
      { to: "/setup", label: "Server setup" },
      { to: "/settings", label: "Settings" },
      { to: "/audit", label: "Audit log" },
    ],
  },
];

function FocusOnRouteChange() {
  const loc = useLocation();
  useEffect(() => {
    // Move focus to the main heading on navigation so screen-reader users hear the new page.
    const h = document.getElementById("page-title");
    if (h) {
      h.setAttribute("tabindex", "-1");
      h.focus({ preventScroll: false });
    }
  }, [loc.pathname]);
  return null;
}

function KillSwitchBanner() {
  const { data, reload } = useApi<{ kill_switch: boolean }>("/settings", () => 30_000);
  useEffect(() => {
    // Settings (e.g. the kill switch toggle) announce changes, so the banner doesn't lag up to 30 s behind.
    window.addEventListener(SETTINGS_CHANGED, reload);
    return () => window.removeEventListener(SETTINGS_CHANGED, reload);
  }, [reload]);
  if (!data?.kill_switch) return null;
  return (
    <div className="banner banner-danger" role="alert">
      <strong>Kill switch is ON.</strong> No new test jobs start and running jobs are being stopped. An admin can turn it
      off in Settings.
    </div>
  );
}

function Shell({ me, logout }: { me: Me; logout: () => void }) {
  return (
    <div className="shell">
      <a href="#main" className="skip-link" onClick={(e) => {
        e.preventDefault();
        document.getElementById("main")?.focus();
      }}>
        Skip to main content
      </a>
      <aside className="sidebar" aria-label="Primary">
        <div className="brand">
          <span className="brand-mark" aria-hidden="true">◎</span>
          <span>
            AX Launchpad
            <small>Agent experience testing</small>
          </span>
        </div>
        <nav>
          {NAV.map((g) => (
            <div key={g.section} className="nav-group">
              <p className="nav-section">{g.section}</p>
              <ul>
                {g.items.map((it) => (
                  <li key={it.to}>
                    <NavLink to={it.to} end={it.end} className={({ isActive }) => (isActive ? "nav-link active" : "nav-link")}>
                      {it.label}
                    </NavLink>
                  </li>
                ))}
              </ul>
            </div>
          ))}
        </nav>
        <div className="sidebar-foot">
          <p>
            Signed in as <strong>{me.name}</strong>
            <br />
            <span className="muted">Role: {me.role}</span>
          </p>
          <button type="button" className="btn btn-small" onClick={logout}>
            Sign out
          </button>
        </div>
      </aside>
      <div className="content">
        <KillSwitchBanner />
        <main id="main" tabIndex={-1}>
          <FocusOnRouteChange />
          <Routes>
            <Route path="/" element={<Dashboard />} />
            <Route path="/guide" element={<Guide />} />
            <Route path="/targets" element={<Targets />} />
            <Route path="/suites" element={<Suites />} />
            <Route path="/suites/new" element={<Suites startWizard />} />
            <Route path="/suites/:id" element={<SuiteDetail />} />
            <Route path="/runs" element={<Runs />} />
            <Route path="/runs/:id" element={<RunDetail />} />
            <Route path="/jobs/:id" element={<JobDetail />} />
            <Route path="/schedules" element={<Schedules />} />
            <Route path="/agents" element={<Agents />} />
            <Route path="/packs" element={<Packs />} />
            <Route path="/packs/:pack" element={<Packs />} />
            <Route path="/setup" element={<ServerSetup />} />
            <Route path="/settings" element={<Settings />} />
            <Route path="/audit" element={<Audit />} />
            <Route path="*" element={<NotFound />} />
          </Routes>
        </main>
      </div>
    </div>
  );
}

export default function App() {
  const [token, setTok] = useState<string | null>(getToken());
  const [me, setMe] = useState<Me | null>(null);
  const [checking, setChecking] = useState<boolean>(!!token);
  // A tab opened without a token (Cmd-click, pasted link) first asks the other open tabs for theirs.
  const [asking, setAsking] = useState<boolean>(!token);
  const [message, setMessage] = useState<string | null>(null);
  // Whether the server still waits for its first admin (asked without a token; null while asking).
  const [needsSetup, setNeedsSetup] = useState<boolean | null>(null);

  const logout = useCallback(() => {
    signOutEverywhere();
    setMessage(null);
    setTok(null);
    setMe(null);
  }, []);

  useEffect(() => {
    onUnauthorized(() => {
      setMessage("Your session token is missing, revoked or expired. Paste a valid token to continue.");
      setTok(null);
      setMe(null);
    });
    initTabSession(() => {
      setMessage("You signed out in another tab.");
      setTok(null);
      setMe(null);
    });
    let alive = true;
    if (!getToken()) {
      requestTokenFromOtherTabs().then((t) => {
        if (!alive) return;
        if (t && !getToken()) {
          setToken(t);
          setTok(t);
        }
        setAsking(false);
      });
    } else {
      setAsking(false);
    }
    // A sign-in link (#token=…) pasted into a tab that is already open is a hash-only navigation: no reload.
    const onHash = () => {
      if (captureTokenFromUrl()) {
        setMessage(null);
        setTok(getToken());
      }
    };
    window.addEventListener("hashchange", onHash);
    return () => {
      alive = false;
      window.removeEventListener("hashchange", onHash);
    };
  }, []);

  useEffect(() => {
    if (token || needsSetup !== null) return;
    apiGet<{ needs_setup: boolean }>("/setup")
      .then((r) => setNeedsSetup(r.needs_setup))
      .catch(() => setNeedsSetup(false));
  }, [token, needsSetup]);

  useEffect(() => {
    if (!token) {
      setChecking(false);
      return;
    }
    setChecking(true);
    apiGet<Me>("/me")
      .then((m) => {
        setMe(m);
        setMessage(null);
      })
      .catch((e: unknown) => {
        setMessage(e instanceof Error ? e.message : String(e));
        setMe(null);
      })
      .finally(() => setChecking(false));
  }, [token]);

  if (checking || (asking && !token)) return <Loading label="Signing in…" />;
  if (!token && needsSetup === null) return <Loading label="Loading…" />;
  if (!token && needsSetup)
    return (
      <Welcome
        code={pendingSetupCode()}
        onDone={(t) => {
          forgetSetupCode();
          window.location.replace(window.location.pathname + window.location.search + "#/setup");
          setNeedsSetup(false);
          setToken(t);
          setTok(t);
        }}
      />
    );
  if (!token || !me)
    return (
      <Login
        message={
          message ??
          (pendingSetupCode() ? "This server is already set up. Sign in with your sign-in link, or ask an admin for one." : null)
        }
        onLogin={(t) => {
          setToken(t);
          setTok(t);
          setAsking(false);
        }}
      />
    );

  return (
    <AuthContext.Provider value={{ me, logout }}>
      <HashRouter>
        <Shell me={me} logout={logout} />
      </HashRouter>
    </AuthContext.Provider>
  );
}
