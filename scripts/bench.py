#!/usr/bin/env python3
"""Local benchmarks with real FFmpeg, written to docs/benchmarks.json and docs/images/*.png.

Measures, on whatever machine runs it (numbers are machine-specific, not targets):

1. end-to-end job wall time (probe -> encode -> validate -> quality gate -> publish)
   for generated test patterns of several lengths, for the 360p-only and 360p+720p ladders;
2. API latency (p50/p95) for the main read routes through the in-process ASGI client;
3. the cost ledger: admission estimate vs. measured (wall time x the illustrative rate card).

Usage: python scripts/bench.py [--out docs] [--quick]
Needs: pip install -e ".[dev,bench]" and FFmpeg on PATH.
"""

from __future__ import annotations

import argparse
import json
import platform
import tempfile
import time
from decimal import Decimal
from pathlib import Path

LIGHT = {"surface": "#ffffff", "text": "#191919", "muted": "#666666", "grid": "#e6e6e6",
         "s1": "#257de0", "s2": "#f47230", "s3": "#00b894"}


def run_jobs(tmp: Path, durations: list[int]) -> list[dict]:
    from medianimbus.config import load_settings
    from medianimbus.fixtures import make_test_pattern
    from medianimbus.service import MediaNimbus
    from medianimbus.worker import Worker

    svc = MediaNimbus(load_settings(tmp / "home", budget_cap=Decimal("100"), max_jobs=1000))
    oid, _ = svc.create_owner("bench")
    rows = []
    for profile, size in (("fixed360", "640x360"), ("standard", "1280x720")):
        for d in durations:
            src = make_test_pattern(tmp / f"{profile}-{d}.mp4", seconds=d, size=size)
            job = svc.submit_file(oid, src, profile=profile, speech=False)
            t0 = time.perf_counter()
            Worker(svc, log=lambda *_: None).run(once=True)
            wall = time.perf_counter() - t0
            v = svc.job_view(oid, job["job_id"])
            cost = svc.cost_view(oid, job["job_id"])
            q = v["attempts"][0]["receipts"].get("quality", {}).get("variants", {})
            rows.append({"profile": profile, "source": size, "duration_s": d, "state": v["state"],
                         "wall_s": round(wall, 2), "realtime_factor": round(wall / d, 3),
                         "renditions": v["renditions"], "estimate_usd": cost["estimated"]["total"], "estimate_compute_usd": cost["estimated"]["compute"],
                         "measured_usd": cost["measured"],
                         "ssim": {k: x.get("objective", {}).get("ssim") for k, x in q.items()}})
            print(f"  {profile:9} {d:>3}s -> {v['state']} in {wall:.1f}s", flush=True)
    return rows, svc, oid


def api_latency(svc, oid, n: int) -> dict:
    from fastapi.testclient import TestClient

    from medianimbus.api import create_app

    token = svc.issue_token(oid)
    c = TestClient(create_app(svc.settings, svc))
    h = {"Authorization": f"Bearer {token}"}
    job_id = svc.list_jobs(oid)["jobs"][0]["job_id"]
    routes = {"GET /v1/jobs": "/v1/jobs", "GET /v1/jobs/{id}": f"/v1/jobs/{job_id}",
              "GET /v1/jobs/{id}/events": f"/v1/jobs/{job_id}/events", "GET /v1/jobs/{id}/cost": f"/v1/jobs/{job_id}/cost",
              "POST /v1/jobs/{id}/playback": f"/v1/jobs/{job_id}/playback"}
    out = {}
    for name, path in routes.items():
        xs = []
        for _ in range(n):
            t0 = time.perf_counter()
            r = c.post(path, headers=h) if name.startswith("POST") else c.get(path, headers=h)
            xs.append((time.perf_counter() - t0) * 1000)
            assert r.status_code == 200, (name, r.status_code)
        xs.sort()
        out[name] = {"n": n, "p50_ms": round(xs[n // 2], 2), "p95_ms": round(xs[int(n * 0.95) - 1], 2)}
    return out


def _axes(ax, plt):
    ax.set_facecolor(LIGHT["surface"])
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(LIGHT["grid"])
    ax.tick_params(colors=LIGHT["muted"], labelsize=9)
    ax.grid(True, color=LIGHT["grid"], linewidth=0.8)
    ax.set_axisbelow(True)


def charts(data: dict, images: Path) -> list[str]:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    images.mkdir(parents=True, exist_ok=True)
    plt.rcParams.update({"font.size": 10, "text.color": LIGHT["text"], "axes.labelcolor": LIGHT["muted"]})
    made = []

    # 1. Wall time vs clip length, one line per ladder (2 series: legend + direct end labels).
    fig, ax = plt.subplots(figsize=(7, 3.8), dpi=150)
    _axes(ax, plt)
    for key, color, label in (("fixed360", LIGHT["s1"], "360p only (640x360 source)"),
                              ("standard", LIGHT["s2"], "360p + 720p (1280x720 source)")):
        rows = [r for r in data["jobs"] if r["profile"] == key]
        xs, ys = [r["duration_s"] for r in rows], [r["wall_s"] for r in rows]
        ax.plot(xs, ys, color=color, linewidth=2, marker="o", markersize=6, label=label,
                markeredgecolor=LIGHT["surface"], markeredgewidth=2)
        ax.annotate(f"{ys[-1]:.1f} s", (xs[-1], ys[-1]), xytext=(6, 0), textcoords="offset points",
                    va="center", fontsize=9, color=LIGHT["text"])
    ax.plot([0, max(r["duration_s"] for r in data["jobs"])], [0, max(r["duration_s"] for r in data["jobs"])],
            color=LIGHT["muted"], linewidth=1, linestyle=(0, (3, 3)), label="real time (1x)")
    ax.set_xlabel("clip length (s)")
    ax.set_ylabel("job wall time (s)")
    ax.set_title("End-to-end job time: probe, encode, validate, quality gate, publish", loc="left",
                 fontsize=11, color=LIGHT["text"])
    ax.legend(frameon=False, fontsize=9, loc="upper left")
    ax.set_xlim(left=0)
    ax.set_ylim(bottom=0)
    fig.tight_layout()
    p = images / "bench-job-time.png"
    fig.savefig(p, facecolor=LIGHT["surface"])
    plt.close(fig)
    made.append(p.name)

    # 2. API latency, horizontal bars (one series: p95, p50 as a tick).
    fig, ax = plt.subplots(figsize=(7, 3.2), dpi=150)
    _axes(ax, plt)
    names = list(data["api"])
    p95 = [data["api"][k]["p95_ms"] for k in names]
    p50 = [data["api"][k]["p50_ms"] for k in names]
    y = range(len(names))
    ax.barh(list(y), p95, color=LIGHT["s1"], height=0.5, label="p95")
    ax.scatter(p50, list(y), color=LIGHT["text"], marker="|", s=200, linewidths=2, label="p50", zorder=3)
    for i, v in enumerate(p95):
        ax.annotate(f"{v:.1f} ms", (v, i), xytext=(6, 0), textcoords="offset points", va="center", fontsize=9)
    ax.set_yticks(list(y), names)
    ax.invert_yaxis()
    ax.grid(axis="y", visible=False)
    ax.set_xlabel("latency (ms), in-process client, SQLite store")
    ax.set_title(f"API read latency ({data['api'][names[0]]['n']} requests per route)", loc="left", fontsize=11)
    ax.legend(frameon=False, fontsize=9, loc="lower right")
    ax.set_xlim(0, max(p95) * 1.25)
    fig.tight_layout()
    p = images / "bench-api-latency.png"
    fig.savefig(p, facecolor=LIGHT["surface"])
    plt.close(fig)
    made.append(p.name)

    # 3. Estimate vs measured cost per job (grouped bars, 2 series).
    fig, ax = plt.subplots(figsize=(7, 3.6), dpi=150)
    _axes(ax, plt)
    jobs = data["jobs"]
    labels = [f"{'360p' if r['profile'] == 'fixed360' else '360+720'}\n{r['duration_s']}s" for r in jobs]
    est = [float(r["estimate_compute_usd"]) * 1000 for r in jobs]
    meas = [float(r["measured_usd"]) * 1000 for r in jobs]
    x = list(range(len(jobs)))
    w = 0.38
    ax.bar([i - w / 2 - 0.01 for i in x], est, width=w, color=LIGHT["s1"], label="estimated compute (reserved at admission)")
    ax.bar([i + w / 2 + 0.01 for i in x], meas, width=w, color=LIGHT["s3"], label="measured (wall time x rate card)")
    ax.set_xticks(x, labels, fontsize=8)
    ax.grid(axis="x", visible=False)
    ax.set_ylabel("USD x 1000 (illustrative card)")
    ax.set_title("Compute cost per job: admission estimate vs measured", loc="left", fontsize=11)
    ax.legend(frameon=False, fontsize=9, loc="upper left")
    fig.tight_layout()
    p = images / "bench-cost.png"
    fig.savefig(p, facecolor=LIGHT["surface"])
    plt.close(fig)
    made.append(p.name)
    return made


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="docs")
    ap.add_argument("--quick", action="store_true", help="fewer clips and requests (CI smoke run)")
    args = ap.parse_args()
    durations = [3, 6] if args.quick else [3, 6, 12, 24]
    out = Path(args.out)
    with tempfile.TemporaryDirectory(prefix="mn-bench-") as tmpd:
        print("Encoding test patterns...", flush=True)
        jobs, svc, oid = run_jobs(Path(tmpd), durations)
        print("Measuring API latency...", flush=True)
        api = api_latency(svc, oid, 50 if args.quick else 200)
    import subprocess

    ffv = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True).stdout.splitlines()[0]
    data = {"machine": {"python": platform.python_version(), "platform": platform.platform(), "cpus": __import__("os").cpu_count(),
                        "ffmpeg": ffv},
            "measured_at": time.strftime("%Y-%m-%d"), "jobs": jobs, "api": api,
            "note": "Local machine numbers, not targets. Costs use the illustrative rate card, not a quote."}
    out.mkdir(parents=True, exist_ok=True)
    (out / "benchmarks.json").write_text(json.dumps(data, indent=2))
    try:
        made = charts(data, out / "images")
        print("charts:", ", ".join(made))
    except ImportError:
        print("matplotlib not installed: skipped charts (pip install -e '.[bench]')")
    print(f"wrote {out / 'benchmarks.json'}")
    return 0 if all(r["state"].startswith("READY") for r in jobs) else 1


if __name__ == "__main__":
    raise SystemExit(main())
