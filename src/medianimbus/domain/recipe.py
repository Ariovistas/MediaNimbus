"""Eligibility checks and deterministic rendition planning (MN-C005, MN-C006).

Pure functions over a normalized probe dict, so they are easy to test and the
same code would run unchanged inside a cloud worker.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from fractions import Fraction

from .errors import UnsupportedMedia

# Release envelope from plan S00 / RELEASE CONTRACT.
MAX_BYTES = 250 * 1024 * 1024
MAX_DURATION_S = 600.0
MAX_LONG_SIDE = 1920
MAX_SHORT_SIDE = 1080
MAX_FPS = Fraction(60)
VIDEO_CODECS = {"h264"}
AUDIO_CODECS = {"aac", "pcm_s16le", "pcm_s24le", "pcm_s16be"}
CONTAINERS = {"mov", "mp4", "m4a", "3gp", "3g2", "mj2"}  # ffprobe reports "mov,mp4,m4a,3gp,3g2,mj2"
PIX_FMTS = {"yuv420p", "yuvj420p"}

SEGMENT_SECONDS = 4
LADDER = (
    # (name, short side, video kbps cap, audio kbps)
    ("360p", 360, 900, 96),
    ("720p", 720, 2500, 128),
)
PROFILES = {"fixed360": ("360p",), "standard": ("360p", "720p")}


@dataclass(frozen=True)
class Rendition:
    name: str
    width: int
    height: int
    video_kbps: int
    audio_kbps: int | None


@dataclass(frozen=True)
class Recipe:
    profile: str
    renditions: tuple[Rendition, ...]
    fps: str
    gop_frames: int
    segment_seconds: int
    has_audio: bool
    source_duration_s: float
    crf: int = 23
    x264_preset: str = "veryfast"
    notes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["renditions"] = [asdict(r) for r in self.renditions]
        d["notes"] = list(self.notes)
        return d

    @property
    def hash(self) -> str:
        return recipe_hash(self)


def recipe_hash(recipe: Recipe) -> str:
    canonical = json.dumps(recipe.to_dict(), sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()


def _even(n: float) -> int:
    v = int(round(n / 2.0)) * 2
    return max(v, 2)


def check_eligibility(probe: dict, size_bytes: int) -> list[str]:
    """Raise UnsupportedMedia for anything outside the envelope; return warnings."""
    warnings: list[str] = []
    if size_bytes > MAX_BYTES:
        raise UnsupportedMedia(f"file is {size_bytes} bytes; the limit is {MAX_BYTES}", code="too_large")
    fmt_names = set(probe.get("format_name", "").split(","))
    if not fmt_names & CONTAINERS:
        raise UnsupportedMedia(f"container {probe.get('format_name')!r} is not MP4/MOV", code="unsupported_container")
    if probe.get("video_codec") not in VIDEO_CODECS:
        raise UnsupportedMedia(f"video codec {probe.get('video_codec')!r} is not H.264", code="unsupported_codec")
    if probe.get("pix_fmt") not in PIX_FMTS:
        raise UnsupportedMedia(
            f"pixel format {probe.get('pix_fmt')!r} is not 8-bit SDR 4:2:0", code="unsupported_pixel_format"
        )
    dur = float(probe.get("duration_s") or 0)
    if dur <= 0:
        raise UnsupportedMedia("duration could not be measured", code="unknown_duration")
    if dur > MAX_DURATION_S:
        raise UnsupportedMedia(f"duration {dur:.1f}s exceeds {MAX_DURATION_S:.0f}s", code="too_long")
    w, h = display_size(probe)
    if max(w, h) > MAX_LONG_SIDE or min(w, h) > MAX_SHORT_SIDE:
        raise UnsupportedMedia(f"{w}x{h} exceeds 1920x1080", code="too_many_pixels")
    fps = Fraction(probe.get("fps") or "0")
    if fps <= 0 or fps > MAX_FPS:
        raise UnsupportedMedia(f"frame rate {fps} is outside 1..60 fps", code="unsupported_frame_rate")
    ac = probe.get("audio_codec")
    if ac is not None and ac not in AUDIO_CODECS:
        raise UnsupportedMedia(f"audio codec {ac!r} is not AAC or PCM", code="unsupported_audio")
    if ac is None:
        warnings.append("source has no audio track; output will be silent")
    return warnings


def display_size(probe: dict) -> tuple[int, int]:
    """Width/height as displayed: sample aspect ratio and rotation applied."""
    w, h = int(probe["width"]), int(probe["height"])
    sar = Fraction(probe.get("sample_aspect_ratio") or "1")
    if sar > 0 and sar != 1:
        w = _even(w * sar)
    if int(probe.get("rotation") or 0) % 180 != 0:
        w, h = h, w
    return w, h


def plan_renditions(probe: dict, profile: str = "standard") -> Recipe:
    """Deterministic ladder from measured properties. Never upscales."""
    if profile not in PROFILES:
        raise UnsupportedMedia(f"unknown profile {profile!r}", code="unknown_profile")
    w, h = display_size(probe)
    short, long_ = min(w, h), max(w, h)
    portrait = h > w
    has_audio = probe.get("audio_codec") is not None
    fps = Fraction(probe["fps"]).limit_denominator(1001)
    notes: list[str] = []
    rungs: list[Rendition] = []
    wanted = PROFILES[profile]
    for name, side, vk, ak in LADDER:
        if name not in wanted:
            continue
        if side > short:
            if name == "360p":
                side = _even(short)
                notes.append(f"source short side {short}px is below 360; kept native size")
            else:
                notes.append(f"{name} skipped: source is {w}x{h}, no upscaling")
                continue
        scale = Fraction(side, short)
        other = _even(long_ * scale)
        rw, rh = (side, other) if portrait else (other, side)
        rungs.append(Rendition(name, rw, rh, vk, ak if has_audio else None))
    gop = max(1, round(fps * SEGMENT_SECONDS))
    return Recipe(
        profile=profile,
        renditions=tuple(rungs),
        fps=f"{fps.numerator}/{fps.denominator}",
        gop_frames=int(gop),
        segment_seconds=SEGMENT_SECONDS,
        has_audio=has_audio,
        source_duration_s=round(float(probe["duration_s"]), 3),
        notes=tuple(notes),
    )


def recipe_from_dict(d: dict) -> Recipe:
    return Recipe(
        profile=d["profile"],
        renditions=tuple(Rendition(**r) for r in d["renditions"]),
        fps=d["fps"],
        gop_frames=d["gop_frames"],
        segment_seconds=d["segment_seconds"],
        has_audio=d["has_audio"],
        source_duration_s=d["source_duration_s"],
        crf=d.get("crf", 23),
        x264_preset=d.get("x264_preset", "veryfast"),
        notes=tuple(d.get("notes", ())),
    )
