import { useState } from "react";
import { api, setToken } from "../api";
import { ErrorNote } from "../ui";

export function SignIn({ onSignedIn }: { onSignedIn: () => void }) {
  const [value, setValue] = useState("");
  const [error, setError] = useState<Error>();
  const [busy, setBusy] = useState(false);
  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setToken(value.trim());
    try {
      await api.me();
      onSignedIn();
    } catch (err) {
      setToken("");
      setError(err as Error);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="signin">
      <div className="card">
        <div className="brand big">
          <Logo /> MediaNimbus
        </div>
        <p className="muted">
          Sign in with an access token. <code>medianimbus serve</code> prints a link that signs you in, or run{" "}
          <code>medianimbus token</code> for a short-lived signed token.
        </p>
        <form onSubmit={submit} className="stack">
          <label>
            Access token
            <input type="password" autoComplete="off" value={value} onChange={(e) => setValue(e.target.value)} placeholder="mn_… or eyJ…" required />
          </label>
          <button className="primary" disabled={busy || !value.trim()}>
            {busy ? "Checking…" : "Sign in"}
          </button>
        </form>
        <ErrorNote error={error} />
        <p className="muted small">The token stays in this browser tab (session storage) and is sent only to this server.</p>
      </div>
    </div>
  );
}

export function Logo() {
  return (
    <svg viewBox="0 0 32 32" width="28" height="28" aria-hidden="true">
      <path d="M9 24h15a6 6 0 0 0 0-12 8 8 0 0 0-15-2A7 7 0 0 0 9 24z" fill="var(--gold)" />
      <path d="M13 15l6 3.5-6 3.5z" fill="var(--bg)" />
    </svg>
  );
}
