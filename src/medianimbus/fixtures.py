"""Generated test media. The repository ships no third-party footage."""

from __future__ import annotations

import subprocess
from pathlib import Path


def make_test_pattern(
    out: Path, *, seconds: float = 12, size: str = "1280x720", fps: int = 30, audio: bool = True,
    ffmpeg: str = "ffmpeg",
) -> Path:
    """H.264/AAC MP4 test pattern with a 1 kHz beep each second (sync marker) and a burnt-in clock."""
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [ffmpeg, "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate={fps}:duration={seconds}"]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=1000:beep_factor=4:sample_rate=48000:duration={seconds}"]
    cmd += [
        "-vf", "drawtext=text='MediaNimbus %{pts\\:hms}':x=24:y=24:fontsize=36:fontcolor=white:box=1:boxcolor=black@0.5",
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-profile:v", "high",
    ]
    if audio:
        cmd += ["-c:a", "aac", "-b:a", "128k", "-shortest"]
    cmd += ["-movflags", "+faststart", str(out)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0 and "drawtext" in r.stderr:
        # FFmpeg builds without libfreetype: retry without the burnt-in clock.
        i = cmd.index("-vf")
        del cmd[i : i + 2]
        r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"could not generate fixture: {r.stderr.strip()[:300]}")
    return out


DEMO_CAPTIONS = [
    # Owner-written captions for the generated clip (the clip itself has no speech).
    {"start": 0.0, "end": 3.5, "text": "This is a generated MediaNimbus test pattern, twelve seconds long."},
    {"start": 3.5, "end": 7.0, "text": "Each beep marks one second so audio and video sync can be checked by ear."},
    {"start": 7.0, "end": 10.0, "text": "The clip was encoded to adaptive HLS, validated and then published."},
    {"start": 10.0, "end": 12.0, "text": "Playback uses a signed grant that expires."},
]


DEMO_SCRIPT = [
    "Welcome to MediaNimbus.",
    "This narration was synthesised on your machine for the demo.",
    "The service found the speech, timed the script to it and built captions.",
    "Every caption stays marked as machine generated until you review it.",
]


def make_spoken_clip(
    out: Path, sentences: list[str] | None = None, *, gap_s: float = 0.8, size: str = "1280x720", fps: int = 30,
    ffmpeg: str = "ffmpeg", lead_in_s: float = 0.5,
) -> tuple[Path, list[dict]]:
    """MP4 with synthetic speech (FFmpeg's built-in flite voice) and the true timeline of each sentence.

    The timeline is ground truth for caption-timing experiments. Needs an FFmpeg
    built with libflite; raises RuntimeError otherwise.
    """
    import json as _json
    import tempfile

    sentences = sentences or DEMO_SCRIPT
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="mn-tts-") as tmp:
        t = Path(tmp)
        parts, timeline, clock = [], [], 0.0

        def silence(seconds: float, name: str) -> Path:
            p = t / name
            subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i",
                            f"anullsrc=r=48000:cl=mono:d={seconds}", str(p)], check=True)
            return p

        parts.append(silence(lead_in_s, "lead.wav"))
        clock += lead_in_s
        for i, text in enumerate(sentences):
            wav = t / f"s{i}.wav"
            safe = text.replace("'", "").replace(":", " ").replace("\\", " ")
            r = subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", f"flite=text='{safe}':voice=slt",
                                "-ar", "48000", "-ac", "1", str(wav)], capture_output=True, text=True)
            if r.returncode != 0:
                raise RuntimeError(f"FFmpeg has no flite voice: {r.stderr.strip()[:200]}")
            dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                        str(wav)], capture_output=True, text=True, check=True).stdout.strip())
            timeline.append({"start": round(clock, 3), "end": round(clock + dur, 3), "text": text})
            parts.append(wav)
            clock += dur
            parts.append(silence(gap_s, f"g{i}.wav"))
            clock += gap_s
        lst = t / "list.txt"
        lst.write_text("".join(f"file '{p.as_posix()}'\n" for p in parts))
        audio = t / "speech.wav"
        subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst), str(audio)],
                       check=True)
        cmd = [ffmpeg, "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i",
               f"testsrc2=size={size}:rate={fps}:duration={clock:.3f}", "-i", str(audio),
               "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k",
               "-shortest", "-movflags", "+faststart", str(out)]
        subprocess.run(cmd, check=True)
    out.with_suffix(".timeline.json").write_text(_json.dumps(timeline, indent=2))
    return out, timeline
