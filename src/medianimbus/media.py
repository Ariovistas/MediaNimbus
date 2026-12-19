"""FFmpeg adapter: probe, transcode to HLS, poster and independent validation.

All FFmpeg runs use a file-only protocol whitelist (never fetch remote or
referenced URLs), fixed arguments built from the recipe (no user flags), a
timeout and a cancellation check.
"""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from . import hls
from .domain.errors import MediaNimbusError, UnsupportedMedia
from .domain.recipe import Recipe

PROTO = ["-protocol_whitelist", "file"]


class MediaToolError(MediaNimbusError):
    status = 500
    code = "media_tool_failed"
    retryable = True


class Cancelled(MediaNimbusError):
    status = 409
    code = "cancelled"


@dataclass
class Tools:
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    probe_timeout_s: float = 30.0
    encode_timeout_s: float = 900.0


def _run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except FileNotFoundError as e:
        raise MediaToolError(f"{cmd[0]} is not installed or not on PATH", code="ffmpeg_missing") from e
    except subprocess.TimeoutExpired as e:
        raise MediaToolError(f"{Path(cmd[0]).name} timed out after {timeout:.0f}s", code="tool_timeout") from e


def probe(path: Path, tools: Tools) -> dict:
    """Run ffprobe and return a small normalized dict (raw output is kept separately)."""
    r = _run(
        [tools.ffprobe, "-v", "error", *PROTO, "-print_format", "json", "-show_format", "-show_streams", str(path)],
        tools.probe_timeout_s,
    )
    if r.returncode != 0:
        raise UnsupportedMedia(f"ffprobe could not read the file: {r.stderr.strip()[:300]}", code="unreadable_media")
    raw = json.loads(r.stdout or "{}")
    streams = raw.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if v is None:
        raise UnsupportedMedia("no video stream", code="no_video")
    rotation = 0
    for sd in v.get("side_data_list", []) or []:
        if "rotation" in sd:
            rotation = int(sd["rotation"])
    if "rotate" in (v.get("tags") or {}):
        rotation = int(v["tags"]["rotate"])
    rate = v.get("avg_frame_rate") or v.get("r_frame_rate") or "0/1"
    try:
        fps = Fraction(rate) if rate != "0/0" else Fraction(0)
    except (ValueError, ZeroDivisionError):
        fps = Fraction(0)
    sar = v.get("sample_aspect_ratio") or "1:1"
    sar = "1" if sar in ("0:1", "N/A") else sar.replace(":", "/")
    duration = float(raw.get("format", {}).get("duration") or v.get("duration") or 0)
    return {
        "format_name": raw.get("format", {}).get("format_name", ""),
        "duration_s": round(duration, 3),
        "size_bytes": int(raw.get("format", {}).get("size") or 0),
        "video_codec": v.get("codec_name"),
        "profile": v.get("profile"),
        "level": v.get("level"),
        "pix_fmt": v.get("pix_fmt"),
        "width": int(v.get("width") or 0),
        "height": int(v.get("height") or 0),
        "sample_aspect_ratio": sar,
        "rotation": rotation,
        "fps": f"{fps.numerator}/{fps.denominator}",
        "audio_codec": a.get("codec_name") if a else None,
        "audio_channels": int(a.get("channels") or 0) if a else 0,
        "audio_sample_rate": int(a.get("sample_rate") or 0) if a else 0,
    }


def avc_codec_string(profile: str | None, level: int | None) -> str:
    idc = {"High": "64", "Main": "4d", "Baseline": "42", "Constrained Baseline": "42"}.get(profile or "", "64")
    flags = "e0" if profile == "Constrained Baseline" else "00"
    return f"avc1.{idc}{flags}{int(level or 31):02x}"


def _watch(proc: subprocess.Popen, should_stop: Callable[[], bool] | None, timeout: float) -> int:
    start = time.monotonic()
    while True:
        rc = proc.poll()
        if rc is not None:
            return rc
        if should_stop is not None and should_stop():
            proc.terminate()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
            raise Cancelled("stopped on request")
        if time.monotonic() - start > timeout:
            proc.kill()
            raise MediaToolError(f"encode exceeded {timeout:.0f}s", code="tool_timeout")
        time.sleep(0.2)


def encode_rendition(
    source: Path, out_dir: Path, recipe: Recipe, index: int, tools: Tools,
    should_stop: Callable[[], bool] | None = None,
) -> Path:
    r = recipe.renditions[index]
    out_dir.mkdir(parents=True, exist_ok=True)
    seg = recipe.segment_seconds
    vf = f"scale={r.width}:{r.height}:flags=bicubic,setsar=1,format=yuv420p"
    cmd = [
        tools.ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-y", *PROTO, "-i", str(source),
        "-map", "0:v:0", "-vf", vf, "-r", recipe.fps,
        "-c:v", "libx264", "-preset", recipe.x264_preset, "-crf", str(recipe.crf), "-profile:v", "high",
        "-maxrate", f"{r.video_kbps}k", "-bufsize", f"{r.video_kbps * 2}k",
        "-g", str(recipe.gop_frames), "-keyint_min", str(recipe.gop_frames), "-sc_threshold", "0",
        "-force_key_frames", f"expr:gte(t,n_forced*{seg})",
    ]
    if recipe.has_audio:
        cmd += ["-map", "0:a:0", "-c:a", "aac", "-b:a", f"{r.audio_kbps}k", "-ac", "2", "-ar", "48000"]
    cmd += [
        "-f", "hls", "-hls_time", str(seg), "-hls_playlist_type", "vod",
        "-hls_flags", "independent_segments", "-hls_segment_type", "mpegts",
        "-hls_segment_filename", str(out_dir / "seg_%04d.ts"), str(out_dir / "index.m3u8"),
    ]
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except FileNotFoundError as e:
        raise MediaToolError(f"{tools.ffmpeg} is not installed or not on PATH", code="ffmpeg_missing") from e
    rc = _watch(proc, should_stop, tools.encode_timeout_s)
    err = proc.stderr.read().decode(errors="replace") if proc.stderr else ""
    if rc != 0:
        raise MediaToolError(f"ffmpeg exited {rc} for {r.name}: {err.strip()[:300]}")
    return out_dir / "index.m3u8"


def make_poster(source: Path, out: Path, duration_s: float, tools: Tools) -> None:
    at = f"{min(1.0, duration_s / 2):.2f}"
    r = _run(
        [tools.ffmpeg, "-nostdin", "-v", "error", "-y", *PROTO, "-ss", at, "-i", str(source),
         "-frames:v", "1", "-vf", "scale=-2:360,setsar=1", "-q:v", "4", str(out)],
        tools.probe_timeout_s,
    )
    if r.returncode != 0 or not out.exists():
        raise MediaToolError(f"poster failed: {r.stderr.strip()[:200]}")


def build_master(bundle: Path, recipe: Recipe, tools: Tools) -> Path:
    """Write master.m3u8 with bandwidth measured from the produced segments."""
    variants = []
    for r in recipe.renditions:
        rel = f"{r.name}/index.m3u8"
        pl = hls.parse_media((bundle / rel).read_text())
        rates = [
            (bundle / r.name / uri).stat().st_size * 8 / d for d, uri in pl.segments if d > 0
        ]
        total_bits = sum((bundle / r.name / uri).stat().st_size * 8 for _, uri in pl.segments)
        avg = int(total_bits / pl.duration) if pl.duration else 0
        first = bundle / r.name / pl.segments[0][1]
        vp = probe_stream(first, tools)
        codecs = avc_codec_string(vp.get("profile"), vp.get("level"))
        if recipe.has_audio:
            codecs += ",mp4a.40.2"
        variants.append(hls.Variant(rel, int(max(rates)), avg, (r.width, r.height), codecs))
    path = bundle / "master.m3u8"
    path.write_text(hls.write_master(variants))
    return path


def probe_stream(path: Path, tools: Tools) -> dict:
    r = _run(
        [tools.ffprobe, "-v", "error", *PROTO, "-print_format", "json", "-show_streams", "-show_format", str(path)],
        tools.probe_timeout_s,
    )
    if r.returncode != 0:
        raise MediaToolError(f"ffprobe failed on output: {r.stderr.strip()[:200]}")
    raw = json.loads(r.stdout or "{}")
    v = next((s for s in raw.get("streams", []) if s.get("codec_type") == "video"), {})
    a = next((s for s in raw.get("streams", []) if s.get("codec_type") == "audio"), None)
    return {
        "width": v.get("width"),
        "height": v.get("height"),
        "profile": v.get("profile"),
        "level": v.get("level"),
        "pix_fmt": v.get("pix_fmt"),
        "has_audio": a is not None,
        "duration_s": float(raw.get("format", {}).get("duration") or 0),
    }


def validate_bundle(bundle: Path, recipe: Recipe, tools: Tools, tolerance: float = 0.5) -> dict:
    """Independent checks on what was written. Returns a validation receipt.

    Raises UnsupportedMedia(code='validation_failed') with the problem list if any check fails.
    """
    problems: list[str] = []
    variants_report = []
    try:
        variants = hls.parse_master((bundle / "master.m3u8").read_text())
    except (OSError, hls.PlaylistError) as e:
        raise UnsupportedMedia(f"master playlist invalid: {e}", code="validation_failed") from e
    expected = {f"{r.name}/index.m3u8": r for r in recipe.renditions}
    if {v.uri for v in variants} != set(expected):
        problems.append(f"variants {[v.uri for v in variants]} do not match recipe {sorted(expected)}")
    for v in variants:
        r = expected.get(v.uri)
        base = (bundle / v.uri).parent
        try:
            pl = hls.parse_media((bundle / v.uri).read_text())
        except (OSError, hls.PlaylistError) as e:
            problems.append(f"{v.uri}: {e}")
            continue
        problems += [f"{v.uri}: {p}" for p in hls.check_media_playlist(pl, base, recipe.source_duration_s, tolerance)]
        # Decode every segment of the variant end to end; any decoder error fails validation.
        dec = _run(
            [tools.ffmpeg, "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file",
             "-i", str(bundle / v.uri), "-f", "null", "-"],
            tools.encode_timeout_s,
        )
        if dec.returncode != 0 or dec.stderr.strip():
            problems.append(f"{v.uri}: decode errors: {dec.stderr.strip()[:200] or 'exit ' + str(dec.returncode)}")
        # Count decoded video frames across the whole variant: a truncated or blank segment
        # shows up as missing frames even when the decoder reports no error.
        cnt = _run(
            [tools.ffprobe, "-v", "error", *PROTO, "-count_frames", "-select_streams", "v:0",
             "-show_entries", "stream=nb_read_frames", "-of", "json", str(bundle / v.uri)],
            tools.encode_timeout_s,
        )
        try:
            frames = int(json.loads(cnt.stdout)["streams"][0]["nb_read_frames"])
        except (ValueError, KeyError, IndexError, TypeError):
            frames = 0
        fps = Fraction(recipe.fps)
        expected_frames = recipe.source_duration_s * fps
        if abs(frames - expected_frames) > tolerance * fps + 1:
            problems.append(f"{v.uri}: decoded {frames} frames, expected about {float(expected_frames):.0f}")
        out = probe_stream(base / pl.segments[0][1], tools) if pl.segments else {}
        if r and (out.get("width"), out.get("height")) != (r.width, r.height):
            problems.append(f"{v.uri}: decoded size {out.get('width')}x{out.get('height')} != {r.width}x{r.height}")
        if out and out.get("has_audio") != recipe.has_audio:
            problems.append(f"{v.uri}: audio present={out.get('has_audio')} but recipe has_audio={recipe.has_audio}")
        variants_report.append(
            {
                "uri": v.uri,
                "segments": len(pl.segments),
                "duration_s": round(pl.duration, 3),
                "target_duration": pl.target_duration,
                "bandwidth": v.bandwidth,
                "resolution": f"{out.get('width')}x{out.get('height')}",
                "decoded_frames": frames,
            }
        )
    if not (bundle / "poster.jpg").is_file():
        problems.append("poster.jpg missing")
    if problems:
        raise UnsupportedMedia("; ".join(problems), code="validation_failed")
    return {"ok": True, "tolerance_s": tolerance, "source_duration_s": recipe.source_duration_s, "variants": variants_report}
