import time

import pytest

from medianimbus import captions as cap
from medianimbus import grants, hls
from medianimbus.domain.errors import InvalidRequest, NotFound
from medianimbus.summary import extractive, summarize, validate_claims


def test_vtt_roundtrip_and_normalization():
    raw = [
        {"start": 2.0, "end": 4.0, "text": "second <b>cue</b>"},
        {"start": -1.0, "end": 2.5, "text": "  first   cue "},
        {"start": 5.0, "end": 5.0, "text": "zero length"},
        {"start": 6.0, "end": 99.0, "text": "runs past the end"},
        {"start": 7.0, "end": 8.0, "text": "   "},
    ]
    cues, notes = cap.normalize(raw, duration_s=10.0)
    assert [(c.id, c.start, c.end, c.text) for c in cues] == [
        ("c001", 0.0, 2.0, "first cue"), ("c002", 2.0, 4.0, "second cue"), ("c003", 6.0, 10.0, "runs past the end")]
    assert len(notes) >= 3
    parsed = cap.parse_vtt(cap.to_vtt(cues))
    assert [(p["start"], p["end"], p["text"]) for p in parsed] == [(c.start, c.end, c.text) for c in cues]


def test_vtt_rejects_non_vtt():
    with pytest.raises(InvalidRequest):
        cap.parse_vtt("1\n00:00:01,000 --> 00:00:02,000\nhello")


def test_summary_claims_cite_real_cues():
    cues, _ = cap.normalize([{"start": i, "end": i + 1, "text": t} for i, t in enumerate(
        ["HLS packaging splits video into segments", "segments are validated before publication", "the weather"])], 10)
    s = extractive(cues, max_claims=2)
    assert all(set(c["cue_ids"]) <= {x.id for x in cues} for c in s["claims"])
    with pytest.raises(ValueError):
        validate_claims('{"claims":[{"text":"made up","cue_ids":["c999"]}]}', cues)
    ok = validate_claims('{"claims":[{"text":"about segments","cue_ids":["c001","c002"]}]}', cues)
    assert ok[0]["start"] == 0 and ok[0]["end"] == 2


def test_model_failure_falls_back_to_extractive(monkeypatch):
    monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:9")  # nothing listens here
    cues, _ = cap.normalize([{"start": 0, "end": 1, "text": "hello world from the clip"}], 5)
    s = summarize(cues, "ollama")
    assert s["engine"] == "extractive" and "warning" in s and s["claims"]


def test_hls_parsing_and_unsafe_uris(tmp_path):
    (tmp_path / "seg_0000.ts").write_bytes(b"x")
    text = "#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXT-X-PLAYLIST-TYPE:VOD\n#EXTINF:4.0,\nseg_0000.ts\n#EXT-X-ENDLIST\n"
    pl = hls.parse_media(text)
    assert pl.duration == 4.0 and pl.endlist
    assert hls.check_media_playlist(pl, tmp_path, 4.2) == []
    assert hls.check_media_playlist(pl, tmp_path, 6.0)  # duration mismatch reported
    for bad in ("https://evil.example/seg.ts", "../secret.ts", "/etc/passwd"):
        with pytest.raises(hls.PlaylistError):
            hls.parse_media(text.replace("seg_0000.ts", bad))


def test_grants_sign_verify_tamper_expire():
    secret = b"k" * 32
    tok, _ = grants.issue(secret, job_id="j", owner_id="o", manifest_hash="m", ttl=60)
    assert grants.verify(secret, tok)["j"] == "j"
    with pytest.raises(NotFound):
        grants.verify(secret, tok[:-2] + "AA")
    with pytest.raises(NotFound):
        grants.verify(b"x" * 32, tok)
    old, _ = grants.issue(secret, job_id="j", owner_id="o", manifest_hash="m", ttl=-1)
    time.sleep(0.01)
    with pytest.raises(NotFound):
        grants.verify(secret, old)
