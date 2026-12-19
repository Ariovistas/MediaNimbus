import { useEffect, useState } from "react";
import { api, getToken, setToken } from "./api";
import { parseRoute, type Route } from "./lib";
import { Audit } from "./pages/Audit";
import { JobDetail } from "./pages/JobDetail";
import { Library } from "./pages/Library";
import { Settings } from "./pages/Settings";
import { Logo, SignIn } from "./pages/SignIn";
import { Upload } from "./pages/Upload";

const NAV: [Route["page"], string, string][] = [["library", "#/", "Library"], ["upload", "#/upload", "Upload"], ["settings", "#/settings", "Cost & settings"], ["audit", "#/audit", "Audit"]];

export function App() {
  const [route, setRoute] = useState<Route>(() => parseRoute(location.hash));
  const [me, setMe] = useState<{ name: string; owner_id: string; kind: string }>();
  const [signedIn, setSignedIn] = useState(!!getToken());
  const [version, setVersion] = useState("");

  useEffect(() => {
    const on = () => setRoute(parseRoute(location.hash));
    window.addEventListener("hashchange", on);
    api.health().then((h) => setVersion(h.version)).catch(() => undefined);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  useEffect(() => {
    if (!signedIn) return;
    api.me().then(setMe).catch(() => {
      setToken("");
      setSignedIn(false);
    });
  }, [signedIn]);

  if (!signedIn) return <SignIn onSignedIn={() => setSignedIn(true)} />;
  const signOut = () => {
    setToken("");
    setSignedIn(false);
  };

  return (
    <div className="shell">
      <aside className="side">
        <a className="brand" href="#/">
          <Logo /> MediaNimbus
        </a>
        <nav aria-label="Main">
          {NAV.map(([page, href, label]) => (
            <a key={page} href={href} aria-current={route.page === page || (page === "library" && route.page === "job") ? "page" : undefined}>
              {label}
            </a>
          ))}
        </nav>
        <div className="side-foot">
          {me && (
            <div className="small">
              <div className="strong">{me.name}</div>
              <div className="muted mono">{me.owner_id}</div>
            </div>
          )}
          <button className="ghost small" onClick={signOut}>
            Sign out
          </button>
          {version && <div className="muted small">v{version} · local</div>}
        </div>
      </aside>
      <main className="main" id="main">
        {route.page === "library" && <Library />}
        {route.page === "upload" && <Upload />}
        {route.page === "job" && <JobDetail key={route.id} id={route.id} tab={route.tab} />}
        {route.page === "settings" && <Settings />}
        {route.page === "audit" && <Audit />}
      </main>
    </div>
  );
}
