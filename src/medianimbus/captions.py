"""Transcript cues, normalization and WebVTT (MN-C010)."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass

from .domain.errors import InvalidRequest

MAX_CUES = 2000
MAX_TEXT = 300
_TS = re.compile(r"(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{3})")


@dataclass(frozen=True)
class Cue:
    id: str
    start: float
    end: float
    text: str

    def to_dict(self) -> dict:
        return asdict(self)


def parse_ts(s: str) -> float:
    m = _TS.fullmatch(s.strip())
    if not m:
        raise InvalidRequest(f"bad timestamp {s!r}")
    h, mi, se, ms = m.groups()
    return int(h or 0) * 3600 + int(mi) * 60 + int(se) + int(ms) / 1000


def fmt_ts(t: float) -> str:
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def parse_vtt(text: str) -> list[dict]:
    lines = text.replace("\r\n", "\n").split("\n")
    if not lines or not lines[0].startswith("WEBVTT"):
        raise InvalidRequest("not a WebVTT file (missing WEBVTT header)")
    cues: list[dict] = []
    i, pending_id = 1, None
    while i < len(lines):
        ln = lines[i].strip()
        if "-->" in ln:
            a, b = [x.strip().split(" ")[0] for x in ln.split("-->", 1)]
            body = []
            i += 1
            while i < len(lines) and lines[i].strip():
                body.append(lines[i].strip())
                i += 1
            cues.append({"id": pending_id, "start": parse_ts(a), "end": parse_ts(b), "text": " ".join(body)})
            pending_id = None
        elif ln and not ln.startswith("NOTE"):
            pending_id = ln
        i += 1
    return cues


def normalize(raw: list[dict], duration_s: float) -> tuple[list[Cue], list[str]]:
    """Clean cues: collapse whitespace, drop empties and markup, clamp to the
    media timeline, sort, trim overlaps, assign stable ids. Returns (cues, notes)."""
    if len(raw) > MAX_CUES:
        raise InvalidRequest(f"too many cues ({len(raw)} > {MAX_CUES})")
    notes: list[str] = []
    cleaned = []
    for i, c in enumerate(raw):
        try:
            start, end = float(c["start"]), float(c["end"])
        except (KeyError, TypeError, ValueError) as e:
            raise InvalidRequest(f"cue {i} needs numeric start and end") from e
        text = re.sub(r"<[^>]*>", "", str(c.get("text", "")))
        text = re.sub(r"\s+", " ", text).strip()
        if not text:
            notes.append(f"cue {i} dropped: empty text")
            continue
        if len(text) > MAX_TEXT:
            text = text[:MAX_TEXT].rstrip()
            notes.append(f"cue {i} text trimmed to {MAX_TEXT} characters")
        start = max(0.0, start)
        end = min(end, duration_s) if duration_s > 0 else end
        if end <= start:
            notes.append(f"cue {i} dropped: ends before it starts on the media timeline")
            continue
        cleaned.append((start, end, text, c.get("id")))
    cleaned.sort(key=lambda x: (x[0], x[1]))
    out: list[Cue] = []
    for n, (start, end, text, cid) in enumerate(cleaned, 1):
        if out and start < out[-1].end:
            prev = out[-1]
            if start - prev.start < 0.05:
                notes.append(f"cue {cid or n} overlaps the previous cue; moved after it")
                start = prev.end
                if end <= start:
                    notes.append(f"cue {cid or n} dropped: fully overlapped")
                    continue
            else:
                out[-1] = Cue(prev.id, prev.start, start, prev.text)
                notes.append(f"cue {prev.id} trimmed to end where the next cue starts")
        out.append(Cue(f"c{len(out) + 1:03d}", round(start, 3), round(end, 3), text))
    return out, notes


def to_vtt(cues: list[Cue]) -> str:
    parts = ["WEBVTT", ""]
    for c in cues:
        safe = c.text.replace("-->", "->")
        parts += [c.id, f"{fmt_ts(c.start)} --> {fmt_ts(c.end)}", safe, ""]
    return "\n".join(parts)


# -- transcript -> cues (plan MN-C010 IMPL) -------------------------------------------
MAX_LINE = 42
MAX_LINES = 2
MAX_CPS = 20.0
MIN_CUE_S = 1.0
MAX_CUE_S = 7.0


@dataclass(frozen=True)
class Word:
    start: float
    end: float
    text: str


def words_from_segments(segments: list[dict]) -> list[Word]:
    """Spread each segment's words evenly over its time span when no word timings exist."""
    out: list[Word] = []
    for s in segments:
        if s.get("words"):
            for w in s["words"]:
                t = str(w.get("text", w.get("word", ""))).strip()
                if t:
                    out.append(Word(float(w["start"]), float(w["end"]), t))
            continue
        toks = str(s.get("text", "")).split()
        if not toks:
            continue
        start, end = float(s["start"]), float(s["end"])
        step = max(end - start, 0.001) / len(toks)
        out += [Word(round(start + i * step, 3), round(start + (i + 1) * step, 3), t) for i, t in enumerate(toks)]
    return out


def _wrap(text: str, width: int = MAX_LINE) -> list[str]:
    lines, cur = [], ""
    for w in text.split():
        if cur and len(cur) + 1 + len(w) > width:
            lines.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}".strip()
    if cur:
        lines.append(cur)
    return lines


def segment_words(words: list[Word], duration_s: float | None = None) -> tuple[list[Cue], list[str]]:
    """Group words into readable cues.

    Rules: at most two lines of 42 characters, reading rate <= 20 characters per
    second, 1 to 7 seconds per cue where the speech allows, cues never overlap,
    every word is kept. Anything that cannot meet a rule is listed in the notes.
    """
    notes: list[str] = []
    groups: list[list[Word]] = []
    cur: list[Word] = []
    for w in words:
        cand = cur + [w]
        text = " ".join(x.text for x in cand)
        span = cand[-1].end - cand[0].start
        too_long_text = len(_wrap(text)) > MAX_LINES
        too_long_time = span > MAX_CUE_S
        sentence_break = bool(cur) and cur[-1].text.endswith((".", "?", "!")) and (cur[-1].end - cur[0].start) >= MIN_CUE_S
        gap = bool(cur) and w.start - cur[-1].end > 1.5
        if cur and (too_long_text or too_long_time or sentence_break or gap):
            groups.append(cur)
            cur = [w]
        else:
            cur = cand
    if cur:
        groups.append(cur)
    cues: list[Cue] = []
    for i, g in enumerate(groups):
        text = "\n".join(_wrap(" ".join(w.text for w in g)))
        start = g[0].start
        end = g[-1].end
        next_start = groups[i + 1][0].start if i + 1 < len(groups) else (duration_s or end + MIN_CUE_S)
        chars = len(text.replace("\n", " "))
        # Extend short or fast cues into the silence that follows, never past the next cue.
        wanted = max(end, start + MIN_CUE_S, start + chars / MAX_CPS)
        end = min(max(end, wanted), next_start, start + MAX_CUE_S) if next_start > end else end
        if duration_s:
            end = min(end, duration_s)
        if cues and start < cues[-1].end:
            start = cues[-1].end
        if end <= start:
            notes.append(f"cue {i + 1}: no room on the timeline; kept with minimum length")
            end = start + 0.2
        cue = Cue(f"c{len(cues) + 1:03d}", round(start, 3), round(end, 3), text)
        dur = cue.end - cue.start
        cps = chars / dur if dur > 0 else 0.0
        if cps > MAX_CPS:
            notes.append(f"{cue.id}: reading rate {cps:.1f} chars/s is above {MAX_CPS:.0f} (speech is fast)")
        if dur < MIN_CUE_S - 1e-6:
            notes.append(f"{cue.id}: shorter than {MIN_CUE_S:.0f} s (next speech starts soon)")
        cues.append(cue)
    return cues, notes


def content_hash(cues: list[Cue]) -> str:
    import hashlib
    import json

    canon = json.dumps([c.to_dict() for c in cues], sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canon.encode()).hexdigest()[:24]
