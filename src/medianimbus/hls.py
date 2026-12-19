"""Minimal HLS playlist parsing and checks, written independently of FFmpeg.

Validation never trusts FFmpeg's exit code alone (plan S04 / MEDIA ENGINEERING):
it re-reads what was written and checks it against the recipe.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

_ATTR = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')


class PlaylistError(ValueError):
    pass


@dataclass
class MediaPlaylist:
    target_duration: int
    segments: list[tuple[float, str]] = field(default_factory=list)
    endlist: bool = False
    playlist_type: str | None = None
    version: int | None = None

    @property
    def duration(self) -> float:
        return sum(d for d, _ in self.segments)


@dataclass
class Variant:
    uri: str
    bandwidth: int
    average_bandwidth: int | None
    resolution: tuple[int, int] | None
    codecs: str | None


def _safe_uri(uri: str) -> str:
    if "://" in uri or uri.startswith("/") or ".." in uri.split("/") or "\\" in uri or not uri:
        raise PlaylistError(f"playlist references a non-local or unsafe URI: {uri!r}")
    return uri


def parse_attrs(s: str) -> dict[str, str]:
    return {k: v.strip('"') for k, v in _ATTR.findall(s)}


def parse_media(text: str) -> MediaPlaylist:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines or lines[0] != "#EXTM3U":
        raise PlaylistError("missing #EXTM3U header")
    target = None
    pl = MediaPlaylist(target_duration=0)
    pending: float | None = None
    for ln in lines[1:]:
        if ln.startswith("#EXT-X-TARGETDURATION:"):
            target = int(ln.split(":", 1)[1])
        elif ln.startswith("#EXT-X-VERSION:"):
            pl.version = int(ln.split(":", 1)[1])
        elif ln.startswith("#EXT-X-PLAYLIST-TYPE:"):
            pl.playlist_type = ln.split(":", 1)[1]
        elif ln.startswith("#EXTINF:"):
            pending = float(ln.split(":", 1)[1].split(",")[0])
        elif ln == "#EXT-X-ENDLIST":
            pl.endlist = True
        elif ln.startswith("#"):
            continue
        else:
            if pending is None:
                raise PlaylistError(f"segment {ln!r} has no #EXTINF")
            pl.segments.append((pending, _safe_uri(ln)))
            pending = None
    if target is None:
        raise PlaylistError("missing #EXT-X-TARGETDURATION")
    pl.target_duration = target
    return pl


def parse_master(text: str) -> list[Variant]:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines or lines[0] != "#EXTM3U":
        raise PlaylistError("missing #EXTM3U header")
    variants: list[Variant] = []
    attrs: dict | None = None
    for ln in lines[1:]:
        if ln.startswith("#EXT-X-STREAM-INF:"):
            attrs = parse_attrs(ln.split(":", 1)[1])
        elif ln.startswith("#"):
            continue
        elif attrs is not None:
            res = None
            if "RESOLUTION" in attrs:
                w, h = attrs["RESOLUTION"].lower().split("x")
                res = (int(w), int(h))
            variants.append(
                Variant(
                    uri=_safe_uri(ln),
                    bandwidth=int(attrs["BANDWIDTH"]),
                    average_bandwidth=int(attrs["AVERAGE-BANDWIDTH"]) if "AVERAGE-BANDWIDTH" in attrs else None,
                    resolution=res,
                    codecs=attrs.get("CODECS"),
                )
            )
            attrs = None
    if not variants:
        raise PlaylistError("master playlist lists no variants")
    return variants


def check_media_playlist(pl: MediaPlaylist, base: Path, expected_duration: float, tolerance: float = 0.5) -> list[str]:
    """Return a list of problems (empty means OK)."""
    problems = []
    if not pl.endlist:
        problems.append("no #EXT-X-ENDLIST (not a complete VOD playlist)")
    if pl.playlist_type != "VOD":
        problems.append(f"playlist type is {pl.playlist_type!r}, expected VOD")
    if not pl.segments:
        problems.append("no segments")
    for d, uri in pl.segments:
        f = base / uri
        if not f.is_file() or f.stat().st_size == 0:
            problems.append(f"segment {uri} is missing or empty")
        if round(d) > pl.target_duration:
            problems.append(f"segment {uri} lasts {d:.3f}s, above target {pl.target_duration}s")
    if abs(pl.duration - expected_duration) > tolerance:
        problems.append(f"playlist lasts {pl.duration:.3f}s, source {expected_duration:.3f}s (tolerance {tolerance}s)")
    return problems


def write_master(variants: list[Variant]) -> str:
    out = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-INDEPENDENT-SEGMENTS"]
    for v in variants:
        attrs = [f"BANDWIDTH={v.bandwidth}"]
        if v.average_bandwidth:
            attrs.append(f"AVERAGE-BANDWIDTH={v.average_bandwidth}")
        if v.resolution:
            attrs.append(f"RESOLUTION={v.resolution[0]}x{v.resolution[1]}")
        if v.codecs:
            attrs.append(f'CODECS="{v.codecs}"')
        out.append("#EXT-X-STREAM-INF:" + ",".join(attrs))
        out.append(v.uri)
    return "\n".join(out) + "\n"
