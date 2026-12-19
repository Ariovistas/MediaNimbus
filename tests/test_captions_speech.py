"""MN-C010 captions from word timings, script alignment and revision history."""

import shutil
import subprocess

import pytest

from medianimbus import captions as cap
from medianimbus import speech
from medianimbus.captions import MAX_CPS, MAX_CUE_S, MAX_LINE, MAX_LINES, Word, segment_words, words_from_segments
from medianimbus.domain.errors import InvalidRequest, PreconditionFailed
from medianimbus.fixtures import DEMO_SCRIPT, make_spoken_clip
from medianimbus.worker import Worker

from .conftest import needs_ffmpeg


def _has_flite() -> bool:
    if not shutil.which("ffmpeg"):
        return False
    r = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True)
    return " flite " in r.stdout


needs_flite = pytest.mark.skipif(not _has_flite(), reason="FFmpeg built without the flite voice")
quiet = lambda *_: None  # noqa: E731


def _words(text: str, start=0.0, per=0.3):
    return [Word(round(start + i * per, 3), round(start + (i + 1) * per, 3), w) for i, w in enumerate(text.split())]


def test_words_from_segments_with_and_without_word_timings():
    segs = [{"start": 0, "end": 2, "text": "hello there world"},
            {"start": 3, "end": 4, "words": [{"start": 3, "end": 3.5, "word": " again"}, {"start": 3.5, "end": 4, "text": "now"}]}]
    ws = words_from_segments(segs)
    assert [w.text for w in ws] == ["hello", "there", "world", "again", "now"]
    assert ws[0].start == 0 and ws[2].end == pytest.approx(2, abs=0.01)
    assert words_from_segments([{"start": 0, "end": 1, "text": "   "}]) == []


def test_segmenter_respects_readability_rules():
    text = ("MediaNimbus turns an uploaded video into adaptive streaming renditions with captions and a summary. "
            "Every step is fenced so a stale worker can never publish. Deletes are verified before a receipt is written.")
    cues, notes = segment_words(_words(text, per=0.33), duration_s=60)
    assert " ".join(c.text.replace("\n", " ") for c in cues) == text  # no word lost
    for c in cues:
        lines = c.text.split("\n")
        assert len(lines) <= MAX_LINES and all(len(line) <= MAX_LINE for line in lines)
        assert c.end - c.start <= MAX_CUE_S + 1e-6
    for a, b in zip(cues, cues[1:]):
        assert a.end <= b.start + 1e-9  # never overlap
    fast = [n for n in notes if "reading rate" in n]
    assert all(float(n.split("rate ")[1].split()[0]) > MAX_CPS for n in fast)


def test_segmenter_breaks_on_long_gaps_and_sentences():
    words = _words("First part here.", 0.0) + _words("After a long pause", 5.0)
    cues, _ = segment_words(words, duration_s=10)
    assert len(cues) == 2 and cues[1].start == pytest.approx(5.0)


def test_fast_speech_is_noted_not_dropped():
    words = _words("a " * 60, per=0.02)
    cues, notes = segment_words(words, duration_s=2)
    assert sum(len(c.text.split()) for c in cues) == 60
    assert notes


def test_content_hash_is_stable_and_sensitive():
    cues, _ = segment_words(_words("one two three."), 5)
    assert cap.content_hash(cues) == cap.content_hash(list(cues))
    changed = [cap.Cue(cues[0].id, cues[0].start, cues[0].end, "different")] + list(cues[1:])
    assert cap.content_hash(changed) != cap.content_hash(cues)


def test_align_script_equal_runs_and_proportional():
    words, notes = speech.align_script("One two. Three four five.", [(0.5, 1.5), (3.0, 5.0)])
    assert "aligned 2 sentence" in notes[0]
    assert words[0].start == 0.5 and words[2].start == 3.0
    words, notes = speech.align_script("One two. Three four five.", [(0.0, 10.0)])
    assert "proportionally" in notes[0]
    assert words[-1].end == pytest.approx(10.0, abs=0.01)
    assert speech.align_script("Hello.", [])[0] == []
    assert speech.align_script("   ", [(0, 1)])[1] == ["empty script"]
    with pytest.raises(ValueError):
        speech.align_script("x" * (speech.MAX_SCRIPT_CHARS + 1), [(0, 1)])


def test_choose_engine():
    assert speech.choose_engine("a script") == "align"
    assert speech.choose_engine(None) in (None, "whisper")


def test_script_option_validated(svc, owner):
    oid, _ = owner
    with pytest.raises(InvalidRequest):
        svc.create_upload(oid, filename="a.mp4", size=1, sha256="0" * 64,
                          options={"script": "x" * (speech.MAX_SCRIPT_CHARS + 1)})


@needs_ffmpeg
@needs_flite
def test_speech_intervals_find_each_sentence(tmp_path):
    clip, timeline = make_spoken_clip(tmp_path / "spoken.mp4", DEMO_SCRIPT[:2])
    from medianimbus.media import Tools, probe

    dur = probe(clip, Tools())["duration_s"]
    runs = speech.speech_intervals(clip, dur)
    assert len(runs) == 2
    for (s, _e), truth in zip(runs, timeline):
        assert abs(s - truth["start"]) < 0.4


@needs_ffmpeg
@needs_flite
def test_spoken_clip_gets_aligned_captions_and_review_flow(svc, owner, tmp_path):
    oid, _ = owner
    clip, timeline = make_spoken_clip(tmp_path / "spoken.mp4", DEMO_SCRIPT[:2])
    job = svc.submit_file(oid, clip, profile="fixed360", script=" ".join(DEMO_SCRIPT[:2]))
    Worker(svc, log=quiet).run(once=True)
    jid = job["job_id"]
    v = svc.job_view(oid, jid)
    assert v["state"] == "READY", v
    t = svc.transcript(oid, jid)
    assert t["source"] == "align" and t["review_status"] == "machine_generated" and t["revision"] == 1
    assert abs(t["cues"][0]["start"] - timeline[0]["start"]) < 0.5
    assert "MediaNimbus" in svc.captions_vtt(oid, jid) or t["cues"]
    # Owner edit makes a new revision; stale If-Match is refused; review marks it.
    edited = [dict(c) for c in t["cues"]]
    edited[0]["text"] = "Edited first cue."
    out = svc.put_captions(oid, jid, if_match=1, cues=edited)
    assert out["revision"] == 2
    with pytest.raises(PreconditionFailed):
        svc.review_captions(oid, jid, if_match=1)
    reviewed = svc.review_captions(oid, jid, if_match=2)
    assert reviewed["review_status"] == "reviewed"
    revs = svc.caption_revisions(oid, jid)
    assert [(r["revision"], r["review_status"]) for r in revs] == [(1, "machine_generated"), (2, "reviewed")]
    summ = svc.summary(oid, jid)
    assert summ["captions_review_status"] == "reviewed"
    # Delete removes caption history with the media.
    assert svc.delete_inventory(oid, jid)["removes"]["captions"] == 3
    svc.delete(oid, jid)
    assert svc.store.one("SELECT COUNT(*) AS n FROM caption_revisions WHERE job_id=?", (jid,))["n"] == 0
