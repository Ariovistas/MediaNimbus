import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { ApiError } from "./api";
import { stateInfo } from "./lib";

export function useLoad<T>(fn: () => Promise<T>, deps: unknown[], pollMs?: (data: T | undefined) => number | null) {
  const [data, setData] = useState<T>();
  const [error, setError] = useState<ApiError | Error>();
  const [loading, setLoading] = useState(true);
  const timer = useRef<number | undefined>(undefined);
  const reload = useCallback(async () => {
    try {
      const d = await fn();
      setData(d);
      setError(undefined);
      return d;
    } catch (e) {
      setError(e as Error);
    } finally {
      setLoading(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);
  useEffect(() => {
    let alive = true;
    const tick = async () => {
      const d = await reload();
      const next = pollMs?.(d);
      if (alive && next) timer.current = window.setTimeout(tick, next);
    };
    setLoading(true);
    tick();
    return () => {
      alive = false;
      window.clearTimeout(timer.current);
    };
  }, [reload]);
  return { data, error, loading, reload, setData };
}

export function StatusBadge({ state }: { state: string }) {
  const s = stateInfo(state);
  return (
    <span className={`badge tone-${s.tone}`} title={state}>
      <span aria-hidden="true">{s.icon}</span> {s.label}
    </span>
  );
}

export function ErrorNote({ error, onRetry }: { error?: Error; onRetry?: () => void }) {
  if (!error) return null;
  const api = error instanceof ApiError ? error : undefined;
  return (
    <div className="note bad" role="alert">
      <span aria-hidden="true">✕</span>
      <div>
        <strong>{error.message}</strong>
        {api && (
          <div className="muted small">
            {api.code} · HTTP {api.status}
            {api.traceId && <> · trace <code>{api.traceId}</code></>}
          </div>
        )}
      </div>
      {onRetry && <button className="ghost" onClick={onRetry}>Try again</button>}
    </div>
  );
}

export function Note({ tone = "info", icon, children }: { tone?: "info" | "warn" | "bad" | "ok"; icon?: string; children: ReactNode }) {
  const i = icon ?? { info: "ℹ", warn: "⚠", bad: "✕", ok: "✓" }[tone];
  return (
    <div className={`note ${tone}`}>
      <span aria-hidden="true">{i}</span>
      <div>{children}</div>
    </div>
  );
}

export function Card({ title, actions, children, className = "" }: { title?: ReactNode; actions?: ReactNode; children: ReactNode; className?: string }) {
  return (
    <section className={`card ${className}`}>
      {(title || actions) && (
        <header className="card-head">
          {title && <h2>{title}</h2>}
          {actions && <div className="row">{actions}</div>}
        </header>
      )}
      {children}
    </section>
  );
}

export function KV({ items }: { items: [string, ReactNode][] }) {
  return (
    <dl className="kv">
      {items.map(([k, v]) => (
        <div key={k}>
          <dt>{k}</dt>
          <dd>{v ?? "–"}</dd>
        </div>
      ))}
    </dl>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="empty">{children}</div>;
}

export function Hash({ value, n = 12 }: { value?: string | null; n?: number }) {
  if (!value) return <>–</>;
  const v = value.replace(/^sha256:/, "");
  return (
    <code title={value} className="hash">
      {v.slice(0, n)}…
    </code>
  );
}
