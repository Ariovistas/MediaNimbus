"""Speech to timed words (MN-C009) with two local engines.

* ``whisper``: real speech recognition through the optional ``faster-whisper``
  package (``pip install "medianimbus[speech]"``), with word timestamps. Model
  weights are downloaded by faster-whisper on first use; check their license.
* ``align``: the owner supplies the script and MediaNimbus times it to the speech
  it finds in the audio (FFmpeg ``silencedetect``). This is not recognition: it
  cannot catch words the speaker added or skipped, which is why its captions are
  marked ``machine_generated`` and kept for review like any other.

The engine only returns timed words. Turning words into readable cues (line
length, reading speed, cue duration) is ``captions.segment_words``.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from .captions import Word

MAX_SCRIPT_CHARS = 20_000
_SIL_START = re.compile(r"silence_start: (-?[0-9.]+)")
_SIL_END = re.compile(r"silence_end: ([0-9.]+)")
_SENT = re.compile(r"(?<=[.!?])\s+")


class SpeechUnavailable(RuntimeError):
    pass


def whisper_available() -> bool:
    try:
        import faster_whisper  # type: ignore  # noqa: F401
    except ImportError:
        return False
    return True


def choose_engine(script: str | None) -> str | None:
    if script:
        return "align"
    if whisper_available():
        return "whisper"
    return None


def transcribe(path: Path) -> list[dict]:
    """Segments with word timings from faster-whisper (``[{start, end, text, words:[...]}]``)."""
    if not whisper_available():
        raise SpeechUnavailable("speech engine not installed (pip install 'medianimbus[speech]')")
    from faster_whisper import WhisperModel  # type: ignore

    model = WhisperModel(os.environ.get("MEDIANIMBUS_WHISPER_MODEL", "tiny.en"), device="cpu", compute_type="int8")
    segments, _info = model.transcribe(str(path), language="en", vad_filter=True, word_timestamps=True)
    out = []
    for s in segments:
        words = [{"start": w.start, "end": w.end, "word": w.word} for w in (s.words or [])]
        out.append({"start": s.start, "end": s.end, "text": s.text, "words": words})
    return out


def speech_intervals(path: Path, duration_s: float, *, ffmpeg: str = "ffmpeg", noise_db: float = -35.0,
                     min_silence_s: float = 0.3, timeout: float = 120) -> list[tuple[float, float]]:
    """Where the audio is not silent, as ``[(start, end), ...]``."""
    cmd = [ffmpeg, "-nostdin", "-hide_banner", "-i", str(path), "-vn", "-af",
           f"silencedetect=n={noise_db}dB:d={min_silence_s}", "-f", "null", "-"]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise SpeechUnavailable("could not analyse the audio track")
    silences: list[list[float]] = []
    for line in r.stderr.splitlines():
        if (m := _SIL_START.search(line)):
            silences.append([max(0.0, float(m.group(1))), duration_s])
        elif (m := _SIL_END.search(line)) and silences:
            silences[-1][1] = float(m.group(1))
    speech, t = [], 0.0
    for s, e in silences:
        if s - t > 0.05:
            speech.append((round(t, 3), round(s, 3)))
        t = max(t, e)
    if duration_s - t > 0.05:
        speech.append((round(t, 3), round(duration_s, 3)))
    return speech


def split_sentences(script: str) -> list[str]:
    text = " ".join(script.split())
    return [s for s in _SENT.split(text) if s]


def _spread(words: list[str], start: float, end: float) -> list[Word]:
    weights = [len(w) + 1 for w in words]
    total = sum(weights) or 1
    out, t = [], start
    for w, wt in zip(words, weights):
        d = (end - start) * wt / total
        out.append(Word(round(t, 3), round(t + d, 3), w))
        t += d
    return out


def align_script(script: str, intervals: list[tuple[float, float]]) -> tuple[list[Word], list[str]]:
    """Time a known script against detected speech.

    When the number of speech runs equals the number of sentences (clean narration
    with pauses), each sentence is placed in its own run. Otherwise the words are
    spread over the speech time in proportion to their length.
    """
    if len(script) > MAX_SCRIPT_CHARS:
        raise ValueError(f"script is longer than {MAX_SCRIPT_CHARS} characters")
    sentences = split_sentences(script)
    if not sentences:
        return [], ["empty script"]
    if not intervals:
        return [], ["no speech found in the audio; nothing to align"]
    if len(sentences) == len(intervals):
        words: list[Word] = []
        for sent, (s, e) in zip(sentences, intervals):
            words += _spread(sent.split(), s, e)
        return words, [f"aligned {len(sentences)} sentence(s) to {len(intervals)} speech run(s)"]
    notes = [f"{len(sentences)} sentence(s) vs {len(intervals)} speech run(s): spread proportionally"]
    all_words = [w for s in sentences for w in s.split()]
    speech_total = sum(e - s for s, e in intervals)
    weights = [len(w) + 1 for w in all_words]
    total_w = sum(weights)

    def at(frac: float) -> float:
        target = frac * speech_total
        for s, e in intervals:
            if target <= e - s:
                return s + target
            target -= e - s
        return intervals[-1][1]

    out: list[Word] = []
    acc = 0
    for w, wt in zip(all_words, weights):
        a = at(acc / total_w)
        acc += wt
        out.append(Word(round(a, 3), round(at(acc / total_w), 3), w))
    return out, notes
