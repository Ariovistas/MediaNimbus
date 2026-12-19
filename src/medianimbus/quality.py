"""Objective quality and HLS parity checks (MN-C008, experiment E03).

These run after :func:`media.validate_bundle` and look at things a decode alone
cannot prove:

* **SSIM and PSNR** of each rendition against the source scaled to the same size and
  frame rate (both timelines reset to zero). A very low SSIM means the encode is
  broken and fails validation; a merely low one becomes a warning. One metric is
  never treated as a universal quality claim.
* **Keyframe at every segment start**, in every variant, so players can switch
  renditions at shared decode points.
* **Segment boundary alignment**: every variant has the same segment count and the
  same EXTINF durations (to within one frame).
* **Audio/video start skew** in the first segment, against a 100 ms bound.
"""

from __future__ import annotations

import json
import re
from fractions import Fraction
from pathlib import Path

from . import hls
from .domain.errors import UnsupportedMedia
from .domain.recipe import Recipe
from .media import PROTO, Tools, _run

_SSIM = re.compile(r"SSIM .*All:([0-9.]+)")
_PSNR = re.compile(r"PSNR .*average:([0-9.]+|inf)")


def ssim_psnr(variant_playlist: Path, source: Path, width: int, height: int, fps: str, tools: Tools,
              max_seconds: float = 30.0) -> dict:
    graph = (
        "[0:v]setpts=PTS-STARTPTS[d];"
        f"[1:v]scale={width}:{height}:flags=bicubic,setsar=1,fps={fps},setpts=PTS-STARTPTS[r];"
        "[d]split[d1][d2];[r]split[r1][r2];[d1][r1]ssim;[d2][r2]psnr"
    )
    r = _run(
        [tools.ffmpeg, "-nostdin", "-hide_banner", "-nostats", "-v", "info", *PROTO, "-t", str(max_seconds),
         "-i", str(variant_playlist), *PROTO, "-t", str(max_seconds), "-i", str(source),
         "-lavfi", graph, "-f", "null", "-"],
        tools.encode_timeout_s,
    )
    ssim = _SSIM.search(r.stderr)
    psnr = _PSNR.search(r.stderr)
    if r.returncode != 0 or not ssim or not psnr:
        return {"ok": False, "error": (r.stderr.strip().splitlines() or ["no metrics"])[-1][:200]}
    p = psnr.group(1)
    return {"ok": True, "ssim": round(float(ssim.group(1)), 4), "psnr_db": None if p == "inf" else round(float(p), 2),
            "seconds_compared": max_seconds}


def first_packet(segment: Path, stream: str, tools: Tools) -> dict | None:
    r = _run(
        [tools.ffprobe, "-v", "error", *PROTO, "-select_streams", stream, "-read_intervals", "%+#1",
         "-show_entries", "packet=pts_time,flags", "-of", "json", str(segment)],
        tools.probe_timeout_s,
    )
    try:
        pkts = json.loads(r.stdout or "{}").get("packets", [])
    except json.JSONDecodeError:
        return None
    if not pkts:
        return None
    p = pkts[0]
    return {"pts": float(p.get("pts_time") or 0), "keyframe": "K" in (p.get("flags") or "")}


def check_parity(bundle: Path, recipe: Recipe, source: Path, tools: Tools, *, min_ssim: float = 0.80,
                 warn_ssim: float = 0.92, max_av_skew_ms: float = 100.0, objective: bool = True) -> dict:
    """Return a quality receipt with ``warnings``; raise on a hard failure."""
    problems: list[str] = []
    warnings: list[str] = []
    frame = float(1 / Fraction(recipe.fps)) if Fraction(recipe.fps) > 0 else 0.04
    variants: dict[str, dict] = {}
    durations: dict[str, list[float]] = {}
    for r in recipe.renditions:
        base = bundle / r.name
        pl = hls.parse_media((base / "index.m3u8").read_text())
        durations[r.name] = [d for d, _ in pl.segments]
        non_key = []
        for i, (_, uri) in enumerate(pl.segments):
            pkt = first_packet(base / uri, "v:0", tools)
            if pkt is None or not pkt["keyframe"]:
                non_key.append(i)
        if non_key:
            problems.append(f"{r.name}: segments {non_key[:5]} do not start with a keyframe")
        rep: dict = {"segments": len(pl.segments), "keyframe_starts": len(pl.segments) - len(non_key)}
        if recipe.has_audio and pl.segments:
            v = first_packet(base / pl.segments[0][1], "v:0", tools)
            a = first_packet(base / pl.segments[0][1], "a:0", tools)
            if v and a:
                skew = abs(a["pts"] - v["pts"]) * 1000
                rep["av_start_skew_ms"] = round(skew, 1)
                if skew > max_av_skew_ms:
                    problems.append(f"{r.name}: audio/video start skew {skew:.0f} ms exceeds {max_av_skew_ms:.0f} ms")
        if objective:
            q = ssim_psnr(base / "index.m3u8", source, r.width, r.height, recipe.fps, tools)
            rep["objective"] = q
            if q.get("ok"):
                if q["ssim"] < min_ssim:
                    problems.append(f"{r.name}: SSIM {q['ssim']} is below the {min_ssim} floor")
                elif q["ssim"] < warn_ssim:
                    warnings.append(f"{r.name}: SSIM {q['ssim']} is below {warn_ssim}; review visually")
            else:
                warnings.append(f"{r.name}: objective metrics unavailable ({q.get('error')})")
        variants[r.name] = rep
    names = list(durations)
    aligned = True
    for other in names[1:]:
        a, b = durations[names[0]], durations[other]
        if len(a) != len(b) or any(abs(x - y) > frame + 1e-3 for x, y in zip(a, b)):
            aligned = False
            problems.append(f"segment boundaries differ between {names[0]} and {other}")
    if problems:
        raise UnsupportedMedia("; ".join(problems), code="validation_failed")
    return {"ok": True, "segment_boundaries_aligned": aligned, "variants": variants, "warnings": warnings}
