"""Command line for the local profile. ``medianimbus --help`` lists every command."""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from pathlib import Path

from .config import load_settings
from .domain.errors import MediaNimbusError


def _svc(args, **overrides):
    from .service import MediaNimbus

    return MediaNimbus(load_settings(args.home, **overrides))


def _owner(svc, args) -> str:
    """CLI acts as a local owner by name (default 'demo'); created on first use."""
    row = svc.store.one("SELECT id FROM owners WHERE name=?", (args.owner,))
    if row:
        if not (svc.settings.home / f"token-{args.owner}.txt").exists():
            _save_token(svc, args.owner, svc.rotate_token(row["id"]))  # lost token file: issue a new one
        return row["id"]
    oid, token = svc.create_owner(args.owner)
    _save_token(svc, args.owner, token)
    return oid


def _save_token(svc, name: str, token: str) -> Path:
    p = svc.settings.home / f"token-{name}.txt"
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token + "\n")
    return p


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


def cmd_init(args) -> int:
    svc = _svc(args)
    row = svc.store.one("SELECT id FROM owners WHERE name=?", (args.owner,))
    if row:
        print(f"Owner {args.owner!r} already exists. Token file: {svc.settings.home / f'token-{args.owner}.txt'}")
        return 0
    oid, token = svc.create_owner(args.owner)
    path = _save_token(svc, args.owner, token)
    print(f"Initialised {svc.settings.home}\nOwner {args.owner!r} = {oid}\nToken saved to {path} (keep it private)")
    return 0


def cmd_serve(args) -> int:
    import uvicorn

    from .api import create_app
    from .worker import Worker

    svc = _svc(args)
    _owner(svc, args)
    token = (svc.settings.home / f"token-{args.owner}.txt").read_text().strip()
    stop = threading.Event()
    if not args.no_worker:
        threading.Thread(target=Worker(svc).run, kwargs={"stop": stop}, daemon=True).start()
    print(f"MediaNimbus dashboard: http://{args.host}:{args.port}/#token={token}")
    print("(the token stays in your browser tab; it is never put in a query string)")
    try:
        uvicorn.run(create_app(svc.settings, svc), host=args.host, port=args.port, log_level="warning")
    finally:
        stop.set()
    return 0


def cmd_worker(args) -> int:
    from .worker import Worker

    svc = _svc(args)
    n = Worker(svc, fault=args.fault).run(once=args.once)
    print(f"processed {n} attempt(s)")
    return 0


def cmd_submit(args) -> int:
    svc = _svc(args)
    script = Path(args.script_file).read_text() if args.script_file else None
    job = svc.submit_file(_owner(svc, args), Path(args.file), profile=args.profile, speech=not args.no_speech, script=script)
    _print({k: job[k] for k in ("job_id", "state", "revision", "source")})
    return 0


def cmd_status(args) -> int:
    svc = _svc(args)
    oid = _owner(svc, args)
    if args.job:
        _print(svc.job_view(oid, args.job) | {"events": svc.events(oid, args.job)} if args.events else svc.job_view(oid, args.job))
    else:
        for j in svc.list_jobs(oid, limit=100)["jobs"]:
            print(f"{j['job_id']}  {j['state']:<20} attempt {j['attempt']}  {j['filename']}")
    return 0


def cmd_simple(args) -> int:
    svc = _svc(args)
    oid = _owner(svc, args)
    fn = {"cancel": svc.cancel, "retry": svc.retry, "delete": svc.delete}[args.cmd]
    _print(fn(oid, args.job))
    return 0


def cmd_recover(args) -> int:
    _print(_svc(args).recover())
    return 0


def cmd_fixture(args) -> int:
    from .fixtures import make_test_pattern

    p = make_test_pattern(Path(args.out), seconds=args.seconds, size=args.size, audio=not args.silent)
    print(p)
    return 0


def cmd_spoken_fixture(args) -> int:
    from .fixtures import make_spoken_clip

    p, timeline = make_spoken_clip(Path(args.out))
    print(p)
    print(f"timeline: {p.with_suffix('.timeline.json')} ({len(timeline)} sentences)")
    return 0


def cmd_token(args) -> int:
    svc = _svc(args)
    oid = _owner(svc, args)
    scopes = set(args.scopes.split(",")) if args.scopes else {"media.read", "media.write"}
    print(svc.issue_token(oid, scopes=scopes, ttl=args.ttl))
    return 0


def cmd_owner(args) -> int:
    svc = _svc(args)
    row = svc.store.one("SELECT id FROM owners WHERE name=?", (args.name,))
    if row is None:
        print(f"no owner named {args.name!r}", file=sys.stderr)
        return 2
    svc.set_owner_disabled(row["id"], args.action == "disable")
    print(f"owner {args.name!r} {args.action}d")
    return 0


def cmd_events(args) -> int:
    svc = _svc(args)
    payload = json.loads(Path(args.file).read_text())
    records = payload.get("Records", payload) if isinstance(payload, dict) else payload
    _print(svc.ingest_events(records))
    return 0


def cmd_reconcile(args) -> int:
    svc = _svc(args)
    _print({"reconcile": svc.reconcile(), "dispatch": svc.dispatch()})
    return 0


def cmd_sweep(args) -> int:
    from . import retention

    _print(retention.sweep(_svc(args), dry_run=args.dry_run))
    return 0


def cmd_admission(args) -> int:
    _print(_svc(args).set_admission(args.state == "on", actor="cli"))
    return 0


def cmd_evidence(args) -> int:
    svc = _svc(args)
    data = svc.evidence(_owner(svc, args), args.job)
    out = Path(args.out or f"evidence-{args.job}.json")
    out.write_text(json.dumps(data, indent=2, default=str))
    print(out)
    return 0


def cmd_experiments(args) -> int:
    from .experiments import run_all

    return run_all(Path(args.out), only=args.only)


def cmd_demo(args) -> int:
    from .demo import run_demo

    return run_demo(Path(args.dir), keep=args.keep)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="medianimbus", description="MediaNimbus: durable media jobs into validated private HLS")
    p.add_argument("--home", help="data directory (default ./.medianimbus or $MEDIANIMBUS_HOME)")
    p.add_argument("--owner", default="demo", help="local owner name for CLI actions (default demo)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="create the data directory and an owner token").set_defaults(fn=cmd_init)
    s = sub.add_parser("serve", help="run the API, dashboard and a worker on 127.0.0.1")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8040)
    s.add_argument("--no-worker", action="store_true", help="do not start the in-process worker")
    s.set_defaults(fn=cmd_serve)
    w = sub.add_parser("worker", help="process queued jobs")
    w.add_argument("--once", action="store_true", help="exit when nothing is due")
    w.add_argument("--fault", choices=["crash_before_publish", "lost_start_response"],
                   help="fault injection for recovery tests")
    w.set_defaults(fn=cmd_worker)
    sb = sub.add_parser("submit", help="upload and commit a local file")
    sb.add_argument("file")
    sb.add_argument("--profile", default="standard", choices=["standard", "fixed360"])
    sb.add_argument("--no-speech", action="store_true")
    sb.add_argument("--script-file", help="text the speaker reads; captions are timed to the speech")
    sb.set_defaults(fn=cmd_submit)
    st = sub.add_parser("status", help="list jobs or show one")
    st.add_argument("job", nargs="?")
    st.add_argument("--events", action="store_true")
    st.set_defaults(fn=cmd_status)
    for name in ("cancel", "retry", "delete"):
        c = sub.add_parser(name, help=f"{name} a job")
        c.add_argument("job")
        c.set_defaults(fn=cmd_simple)
    sub.add_parser("recover", help="sweep expired leases and orphaned bundles").set_defaults(fn=cmd_recover)
    fx = sub.add_parser("make-fixture", help="generate a test-pattern MP4")
    fx.add_argument("out")
    fx.add_argument("--seconds", type=float, default=12)
    fx.add_argument("--size", default="1280x720")
    fx.add_argument("--silent", action="store_true")
    fx.set_defaults(fn=cmd_fixture)
    sp = sub.add_parser("make-spoken-fixture", help="generate an MP4 with synthetic speech and its true timeline")
    sp.add_argument("out")
    sp.set_defaults(fn=cmd_spoken_fixture)
    tk = sub.add_parser("token", help="issue a short-lived signed access token for the owner")
    tk.add_argument("--scopes", help="comma-separated: media.read,media.write (default both)")
    tk.add_argument("--ttl", type=int, default=3600)
    tk.set_defaults(fn=cmd_token)
    ow = sub.add_parser("owner", help="disable or enable an owner")
    ow.add_argument("action", choices=["disable", "enable"])
    ow.add_argument("name")
    ow.set_defaults(fn=cmd_owner)
    ev = sub.add_parser("events", help="ingest S3 ObjectCreated notifications from a JSON file (replay)")
    ev.add_argument("file")
    ev.set_defaults(fn=cmd_events)
    sub.add_parser("reconcile", help="repair stranded jobs and dispatch due work").set_defaults(fn=cmd_reconcile)
    sw = sub.add_parser("sweep", help="apply the retention policy")
    sw.add_argument("--dry-run", action="store_true")
    sw.set_defaults(fn=cmd_sweep)
    ad = sub.add_parser("admission", help="kill switch: stop or resume admitting new jobs")
    ad.add_argument("state", choices=["on", "off"])
    ad.set_defaults(fn=cmd_admission)
    ex = sub.add_parser("evidence", help="export one job's evidence (events, executions, ledger, audit)")
    ex.add_argument("job")
    ex.add_argument("--out")
    ex.set_defaults(fn=cmd_evidence)
    xp = sub.add_parser("experiments", help="run the plan's local experiments and write evidence JSON")
    xp.add_argument("--out", default="evidence")
    xp.add_argument("--only", help="comma-separated experiment ids, e.g. E01,E03")
    xp.set_defaults(fn=cmd_experiments)
    d = sub.add_parser("demo", help="run the scripted end-to-end demo (no network, no cloud)")
    d.add_argument("--dir", default="demo-run")
    d.add_argument("--keep", action="store_true", help="keep an existing demo directory instead of starting fresh")
    d.set_defaults(fn=cmd_demo)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except MediaNimbusError as e:
        print(f"error [{e.code}]: {e}", file=sys.stderr)
        return 2
