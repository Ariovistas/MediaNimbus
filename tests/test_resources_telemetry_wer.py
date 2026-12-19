"""Scratch reservation (MN-C007), telemetry/redaction (MN-C016) and WER (E05)."""

import io
import json

import pytest

from medianimbus.domain.errors import UnsupportedMedia
from medianimbus.domain.resources import SAFETY_FACTOR, check_scratch, plan_scratch
from medianimbus.telemetry import JsonLog, Metrics, current_trace, redact, trace_var
from medianimbus.wer import corpus_wer, normalize, word_error_rate


def test_scratch_plan_grows_with_duration_and_renditions():
    a = plan_scratch(10_000_000, 60, ["360p"], has_audio=False)
    b = plan_scratch(10_000_000, 60, ["360p", "720p"], has_audio=True)
    c = plan_scratch(10_000_000, 120, ["360p"], has_audio=False)
    assert b.reserved_bytes > a.reserved_bytes and c.reserved_bytes > a.reserved_bytes
    assert a.reserved_bytes == (a.source_bytes + a.output_bytes + a.audio_bytes + a.overhead_bytes) * SAFETY_FACTOR


def test_scratch_check_fails_closed(tmp_path):
    plan = plan_scratch(1_000_000, 10, ["360p"], has_audio=True)
    receipt = check_scratch(plan, plan.reserved_bytes + 1, tmp_path)
    assert receipt["free_bytes"] > 0 and receipt["limit_bytes"] == plan.reserved_bytes + 1
    with pytest.raises(UnsupportedMedia) as e:
        check_scratch(plan, plan.reserved_bytes - 1)
    assert e.value.code == "scratch_insufficient"


@pytest.mark.parametrize(
    "secret",
    [
        "Authorization: Bearer abc.def.ghi",
        "token=mn_ABCDEFGHIJKLMNOPQRST",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0aaaa.c2lnbmF0dXJlc2lnbmF0dXJl",
        "/play/abcDEF123456.sigSIG789",
        "api_key: sk-test-0000000000",
        "https://bucket/x?X-Amz-Signature=abcdef&X-Amz-Credential=AKIAEXAMPLE",
        "password=hunter2",
    ],
)
def test_redact_removes_credentials(secret):
    out = redact(f"before {secret} after")
    for frag in ("abc.def", "ABCDEFGHIJ", "c2lnbmF0", "abcDEF123456", "sk-test-00", "abcdef&", "hunter2"):
        assert frag not in out
    assert out.startswith("before")


def test_redact_private_values_and_short_values():
    assert redact("my-holiday.mp4 uploaded", private=["my-holiday.mp4"]) == "[PRIVATE] uploaded"
    assert redact("ab", private=["ab"]) == "ab"  # too short to redact safely


def test_json_log_carries_trace_and_redacts():
    buf = io.StringIO()
    tok = trace_var.set("trace123")
    try:
        rec = JsonLog(buf).emit("upload", filename="secret-name.mp4", auth="Bearer zzz.yyy.xxx", private=["secret-name.mp4"])
    finally:
        trace_var.reset(tok)
    line = json.loads(buf.getvalue())
    assert line == rec and line["trace_id"] == "trace123"
    assert "secret-name" not in buf.getvalue() and "zzz.yyy" not in buf.getvalue()
    assert current_trace() != "trace123"  # outside the context a fresh id is made


def test_metrics_render_prometheus_text():
    m = Metrics(window=4)
    m.inc("jobs_total", state="READY")
    m.inc("jobs_total", 2, state="READY")
    m.inc('weird_total', label='a"b')
    for s in (0.1, 0.2, 0.3, 0.4, 0.5):
        m.observe("GET /v1/jobs", s)
    text = m.render({"queue_depth": 3, "jobs": {"state=READY": 2}})
    assert 'jobs_total{state="READY"} 3' in text
    assert 'label="a\\"b"' in text
    assert "queue_depth 3" in text and 'jobs{state="READY"} 2' in text
    assert m.percentiles("GET /v1/jobs")["count"] == 4  # bounded window
    assert 'quantile="0.95"' in text
    assert m.percentiles("nothing") == {"count": 0}


def test_wer_basics():
    assert normalize("Hello, World!  It's") == ["hello", "world", "it's"]
    assert word_error_rate("a b c d", "a b c d").wer == 0
    r = word_error_rate("the cat sat on the mat", "the cat sat on mat")
    assert r.deletions == 1 and r.errors == 1 and abs(r.wer - 1 / 6) < 1e-9
    r = word_error_rate("one two", "one three two four")
    assert r.insertions == 2 and r.substitutions == 0
    assert word_error_rate("", "").wer == 0
    assert word_error_rate("", "x").wer == 1.0


def test_corpus_wer_weights_by_reference_words():
    out = corpus_wer([("a b c d", "a b c d"), ("x y", "x z")])
    assert out["clips"] == 2 and out["corpus_wer"] == round(1 / 6, 4)
    assert out["median_clip_wer"] == 0.5  # median of [0.0, 0.5]
    assert out["per_clip"][1]["substitutions"] == 1
