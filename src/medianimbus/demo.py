"""Scripted end-to-end demo: the plan's first vertical slice plus the beta extras.

Everything runs locally against real FFmpeg and the real HTTP API on 127.0.0.1.
No network, no cloud account, no model needed.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import intake
from .config import load_settings
from .fixtures import DEMO_CAPTIONS, DEMO_SCRIPT, make_spoken_clip, make_test_pattern


class Http:
    def __init__(self, base: str, token: str):
        self.base, self.token = base, token

    def call(self, method: str, path: str, body=None, headers: dict | None = None, raw: bytes | None = None, auth=True):
        h = dict(headers or {})
        if auth:
            h["Authorization"] = f"Bearer {self.token}"
        data = raw
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                payload = r.read()
                status = r.status
                ctype = r.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            payload, status, ctype = e.read(), e.code, e.headers.get("Content-Type", "")
        if "json" in ctype:
            return status, json.loads(payload)
        return status, payload


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _quiet(*_args) -> None:
    return None


def _step(n: int, title: str) -> None:
    print(f"\n== {n}. {title}")


def run_demo(root: Path, keep: bool = False) -> int:
    import uvicorn

    from .api import create_app
    from .service import MediaNimbus
    from .worker import Worker

    root = root.resolve()
    if root.exists() and not keep:
        shutil.rmtree(root)
    (root / "media").mkdir(parents=True, exist_ok=True)
    evidence = root / "evidence"
    evidence.mkdir(exist_ok=True)
    home = root / "home"
    lease = {"lease_seconds": 3.0, "heartbeat_seconds": 1.0}
    settings = load_settings(home, **lease)
    svc = MediaNimbus(settings)
    report: dict = {"started_at": time.time(), "checks": {}}
    checks = report["checks"]

    _step(1, "Generate test media (no third-party footage)")
    pattern = make_test_pattern(root / "media" / "test-pattern-720p.mp4", seconds=12, size="1280x720")
    portrait = make_test_pattern(root / "media" / "portrait-silent.mp4", seconds=6, size="360x640", audio=False)
    bad = root / "media" / "unsupported-mpeg4.mov"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=3",
                    "-c:v", "mpeg4", str(bad)], check=True)
    for p in (pattern, portrait, bad):
        print(f"  {p.name:<26} {p.stat().st_size:>9,} bytes")

    oid, token = svc.create_owner("demo")
    from .cli import _save_token

    _save_token(svc, "demo", token)  # lets `medianimbus --home <dir>/home serve` open the same owner
    other_id, other_token = svc.create_owner("someone-else")
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(create_app(settings, svc), host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    http = Http(f"http://127.0.0.1:{port}", token)
    print(f"  local API on http://127.0.0.1:{port} (owner 'demo' and a second owner for isolation checks)")

    _step(2, "Upload through the HTTP API: session -> immutable version -> commit")
    data = pattern.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    s, up = http.call("POST", "/v1/uploads", {"filename": pattern.name, "size": len(data), "sha256": sha,
                                              "profile": "standard", "options": {"speech": False}},
                      headers={"Idempotency-Key": "demo-1"})
    s, ver = http.call("PUT", up["upload_url"], raw=data)
    s, job = http.call("POST", f"/v1/uploads/{up['upload_id']}/commit", {"version_id": ver["version_id"]})
    job_id = job["job_id"]
    s2, again = http.call("POST", f"/v1/uploads/{up['upload_id']}/commit", {"version_id": ver["version_id"]})
    print(f"  source sha256 {sha[:16]}…  version {ver['version_id']}  -> job {job_id} ({job['state']}, HTTP {s})")
    print(f"  repeated commit returned the same job: {again['job_id'] == job_id} (no duplicate job)")
    checks["duplicate_commit_same_job"] = again["job_id"] == job_id

    _step(3, "Kill the worker right before publication")
    env = dict(os.environ, MEDIANIMBUS_LEASE_SECONDS="3", MEDIANIMBUS_HEARTBEAT_SECONDS="1",
               PYTHONPATH=os.pathsep.join([str(Path(__file__).resolve().parents[1]), os.environ.get("PYTHONPATH", "")]))
    proc = subprocess.run([sys.executable, "-m", "medianimbus", "--home", str(home), "worker", "--once",
                           "--fault", "crash_before_publish"], env=env, capture_output=True, text=True)
    for line in proc.stdout.strip().splitlines():
        print("  " + line.strip())
    s, j = http.call("GET", f"/v1/jobs/{job_id}")
    s_play, prob = http.call("POST", f"/v1/jobs/{job_id}/playback")
    print(f"  worker exit code {proc.returncode}; job is {j['state']} (attempt {j['attempt']}), published: {j['published']}")
    print(f"  playback request -> HTTP {s_play} {prob.get('code')}: nothing half-published is visible")
    checks["crash_exit_code"] = proc.returncode
    checks["nothing_published_after_crash"] = j["published"] is None and s_play == 409
    old_fence = svc.store.one("SELECT fence FROM attempts WHERE job_id=? AND n=1", (job_id,))["fence"]

    _step(4, "Recover: lease expires, attempt 1 is fenced off, attempt 2 publishes")
    time.sleep(settings.lease_seconds + 0.5)
    w = Worker(svc, worker_id="demo-worker", log=lambda m: print("  " + m))
    w.run(once=True)
    s, j = http.call("GET", f"/v1/jobs/{job_id}")
    print(f"  job is {j['state']} after attempt {j['attempt']}; renditions {', '.join(j['renditions'])}")
    try:
        svc.store.heartbeat(job_id, 1, old_fence, 30)
        stale_refused = False
    except Exception as e:
        stale_refused = True
        print(f"  a write from the dead attempt 1 is refused: {e}")
    checks["recovered_ready"] = j["state"] == "READY"
    checks["stale_attempt_refused"] = stale_refused
    checks["attempts"] = [(a["n"], a["state"]) for a in j["attempts"]]

    _step(5, "Private playback with a signed, expiring grant")
    s, grant = http.call("POST", f"/v1/jobs/{job_id}/playback")
    s1, master = http.call("GET", grant["manifest_url"], auth=False)
    master_txt = master.decode()
    variant = [ln for ln in master_txt.splitlines() if ln and not ln.startswith("#")][0]
    base = grant["manifest_url"].rsplit("/", 1)[0]
    s2, media_pl = http.call("GET", f"{base}/{variant}", auth=False)
    seg = [ln for ln in media_pl.decode().splitlines() if ln and not ln.startswith("#")][0]
    s3, seg_bytes = http.call("GET", f"{base}/{variant.rsplit('/', 1)[0]}/{seg}", auth=False)
    tampered = grant["manifest_url"].replace("/play/", "/play/x")
    s4, _ = http.call("GET", tampered, auth=False)
    s5, _ = http.call("GET", f"{base}/../state.db", auth=False)
    print("  master.m3u8:\n" + "\n".join("    " + ln for ln in master_txt.strip().splitlines()))
    print(f"  segment {seg}: HTTP {s3}, {len(seg_bytes):,} bytes; tampered grant -> HTTP {s4}; path escape -> HTTP {s5}")
    (evidence / "master.m3u8").write_text(master_txt)
    checks["playback_ok"] = s1 == 200 and s2 == 200 and s3 == 200
    checks["tampered_grant_refused"] = s4 == 404
    checks["path_escape_refused"] = s5 == 404

    _step(6, "Owner isolation")
    s, _ = Http(http.base, other_token).call("GET", f"/v1/jobs/{job_id}")
    s_no, _ = http.call("GET", f"/v1/jobs/{job_id}", auth=False)
    print(f"  another owner asking for this job -> HTTP {s}; no token -> HTTP {s_no}")
    checks["cross_owner_404"] = s == 404
    checks["unauthenticated_401"] = s_no == 401

    _step(7, "Captions (owner-written for this speechless clip) and an evidence-linked summary")
    s, capt = http.call("PUT", f"/v1/jobs/{job_id}/captions", {"cues": DEMO_CAPTIONS}, headers={"If-Match": "0"})
    s_stale, prob = http.call("PUT", f"/v1/jobs/{job_id}/captions", {"cues": DEMO_CAPTIONS}, headers={"If-Match": "0"})
    s, summ = http.call("GET", f"/v1/jobs/{job_id}/summary")
    s, vtt = http.call("GET", f"/v1/jobs/{job_id}/captions.vtt")
    print(f"  saved {len(capt['cues'])} cues as revision {capt['revision']}; a second save with the old revision -> HTTP {s_stale}")
    for c in summ["claims"]:
        print(f"  summary claim [{', '.join(c['cue_ids'])} @ {c['start']:.1f}-{c['end']:.1f}s]: {c['text']}")
    (evidence / "captions.vtt").write_bytes(vtt if isinstance(vtt, bytes) else str(vtt).encode())
    checks["caption_conflict_412"] = s_stale == 412

    _step(8, "More inputs: silent portrait clip, an unsupported codec, a cancelled and deleted job")
    portrait_job = svc.submit_file(oid, portrait, profile="standard")
    bad_job = svc.submit_file(oid, bad)
    w.log = _quiet
    w.run(once=True)
    pj = svc.job_view(oid, portrait_job["job_id"])
    bj = svc.job_view(oid, bad_job["job_id"])
    print(f"  portrait-silent.mp4  -> {pj['state']}, renditions {pj['renditions']}, notes {pj['notes']}")
    print(f"  unsupported-mpeg4.mov -> {bj['state']} ({bj['error']['code']}: {bj['error']['detail']})")
    cj = svc.submit_file(oid, pattern, profile="fixed360")
    cancelled = svc.cancel(oid, cj["job_id"])
    deleted = svc.delete(oid, cj["job_id"])
    deleted_again = svc.delete(oid, cj["job_id"])
    print(f"  queued job cancelled -> {cancelled['state']}; deleted -> {deleted['state']}, "
          f"files removed {sum(v['files_removed'] for v in deleted['receipt']['prefixes'].values())}, "
          f"verified empty {deleted['receipt']['verified_empty']}; repeat delete gives the same receipt: "
          f"{deleted_again['receipt'] == deleted['receipt']}")
    checks["silent_portrait_ready"] = pj["state"] == "READY" and pj["renditions"] == ["360p 360x640"]
    checks["unsupported_failed"] = bj["state"] == "FAILED" and bj["error"]["code"] == "unsupported_codec"
    checks["cancel_then_delete"] = cancelled["state"] == "CANCELED" and deleted["state"] == "DELETED"

    _step(9, "Speech: synthetic narration, captions timed to the script, then reviewed")
    try:
        spoken, truth = make_spoken_clip(root / "media" / "spoken-narration.mp4", size="640x360")
    except (RuntimeError, subprocess.CalledProcessError) as e:
        print(f"  skipped: this FFmpeg has no flite voice ({e})")
    else:
        sj = svc.submit_file(oid, spoken, profile="fixed360", speech=True, script=" ".join(DEMO_SCRIPT))
        w.run(once=True)
        s, tr = http.call("GET", f"/v1/jobs/{sj['job_id']}/transcript")
        s, summ = http.call("GET", f"/v1/jobs/{sj['job_id']}/summary")
        errs = [abs(c["start"] - t["start"]) for c, t in zip(tr["cues"], truth)]
        print(f"  {spoken.name}: {len(tr['cues'])} cues from {tr['source']}, status {tr['review_status']}; "
              f"largest start-time error {max(errs):.2f}s against the true timeline")
        print(f"  summary note before review: {summ['review_note']}")
        s, rev = http.call("POST", f"/v1/jobs/{sj['job_id']}/captions/review", headers={"If-Match": str(tr["revision"])})
        s, summ2 = http.call("GET", f"/v1/jobs/{sj['job_id']}/summary")
        print(f"  after the owner reviews revision {rev['revision']}: status {rev['review_status']}, summary note {summ2['review_note']}")
        checks["script_captions_timed"] = len(tr["cues"]) == len(truth) and max(errs) < 0.5
        checks["review_clears_note"] = tr["review_status"] == "machine_generated" and summ2["review_note"] is None

    _step(10, "Signed access tokens (local stand-in for Cognito) and scopes")
    read_only = svc.issue_token(oid, scopes={"media.read"}, ttl=300)
    ro = Http(http.base, read_only)
    s_list, _ = ro.call("GET", "/v1/jobs")
    s_write, prob = ro.call("POST", f"/v1/jobs/{job_id}/playback")
    s_del, prob_del = ro.call("DELETE", f"/v1/jobs/{job_id}")
    forged = read_only[:-4] + ("AAAA" if not read_only.endswith("AAAA") else "BBBB")
    s_forged, _ = Http(http.base, forged).call("GET", "/v1/jobs")
    print(f"  read-only JWT ({len(read_only)} chars, 5 min): list jobs -> HTTP {s_list}; playback -> HTTP {s_write}; "
          f"delete -> HTTP {s_del} {prob_del.get('code')}; tampered signature -> HTTP {s_forged}")
    checks["read_scope_cannot_delete"] = s_list == 200 and s_del == 403
    checks["forged_jwt_401"] = s_forged == 401

    _step(11, "Storage notifications: replayed, duplicated and malformed events")
    ver = svc.store.one("SELECT v.blob_key, v.version_id FROM upload_versions v JOIN jobs j ON j.upload_id=v.upload_id "
                        "AND j.source_version=v.version_id WHERE j.id=?", (job_id,))
    rec = intake.s3_event(settings.s3_bucket, ver["blob_key"], ver["version_id"])
    out = svc.ingest_events([rec, rec, {"eventSource": "aws:s3", "s3": {}},
                             intake.s3_event("medianimbus-output", "published/x/master.m3u8", "v1")])
    print("  " + "; ".join(o["outcome"] for o in out))
    print("  the same event twice starts nothing new; output-bucket events are ignored, so publishing cannot loop")
    checks["event_dedupe"] = [o["outcome"] for o in out] == ["matched_committed_job", "duplicate", "quarantined",
                                                              "ignored"]

    _step(12, "Kill switch: stop admitting new work")
    svc.set_admission(False, actor="demo")
    s, up2 = http.call("POST", "/v1/uploads", {"filename": "again.mp4", "size": len(data), "sha256": sha,
                                               "profile": "fixed360", "options": {"speech": False}},
                       headers={"Idempotency-Key": "demo-killswitch"})
    s, ver2 = http.call("PUT", up2["upload_url"], raw=data)
    s_ks, prob_ks = http.call("POST", f"/v1/uploads/{up2['upload_id']}/commit", {"version_id": ver2["version_id"]})
    svc.set_admission(True, actor="demo")
    print(f"  admission off -> commit refused with HTTP {s_ks} {prob_ks.get('code')}; switched back on")
    checks["kill_switch_refuses"] = s_ks in (429, 503) and prob_ks.get("code") == "admission_disabled"

    _step(13, "Cost and budget (illustrative AWS-style rate card, not a quote)")
    s, c = http.call("GET", f"/v1/jobs/{job_id}/cost")
    print(f"  job estimate ${c['estimated']['total']} (compute {c['estimated']['compute']}, storage {c['estimated']['storage']}); "
          f"measured local compute ${c['measured']}")
    print(f"  budget: cap ${c['budget']['cap']}, reserved now ${c['budget']['reserved']}, "
          f"admitted {c['budget']['admitted_jobs']}/{c['budget']['max_jobs']} jobs")
    checks["reservations_released"] = c["budget"]["reserved"] == "0"

    s, metrics = http.call("GET", "/metrics")
    wanted = ("jobs_finished_total", "auth_denied_total", "intake_events_total", "budget_cap_usd")
    lines = [ln for ln in metrics.decode().splitlines() if ln.startswith(wanted)]
    print(f"  /metrics ({len(metrics.decode().splitlines())} lines), for example:")
    for ln in lines[:8]:
        print("    " + ln)
    (evidence / "metrics.txt").write_bytes(metrics)

    art = svc.store.one("SELECT * FROM artifacts WHERE job_id=?", (job_id,))
    shutil.copy(svc.blobs.path(f"{art['bundle_key']}/bundle.json"), evidence / "bundle.json")
    (evidence / "events.json").write_text(json.dumps(svc.events(oid, job_id), indent=2))
    report["job_id"] = job_id
    report["finished_at"] = time.time()
    report["all_passed"] = all(v for k, v in checks.items() if isinstance(v, bool))
    (evidence / "demo-report.json").write_text(json.dumps(report, indent=2, default=str))
    server.should_exit = True

    print("\n== Result")
    for k, v in checks.items():
        if isinstance(v, bool):
            print(f"  {'PASS' if v else 'FAIL'}  {k}")
    print(f"\n  Evidence written to {evidence}")
    print(f"  Watch it in your browser:  medianimbus --home {home} serve")
    return 0 if report["all_passed"] else 1
