"""End-to-end tests with real FFmpeg (skipped if FFmpeg is not installed)."""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from medianimbus import media
from medianimbus.domain.errors import UnsupportedMedia
from medianimbus.domain.recipe import recipe_from_dict
from medianimbus.worker import Worker

from .conftest import needs_ffmpeg

pytestmark = needs_ffmpeg
quiet = lambda *_: None  # noqa: E731
SRC = Path(__file__).resolve().parents[1] / "src"


def test_clip_to_validated_hls(svc, owner, media_dir):
    oid, _ = owner
    job = svc.submit_file(oid, media_dir / "clip.mp4", speech=False)
    assert Worker(svc, log=quiet).run(once=True) == 1
    v = svc.job_view(oid, job["job_id"])
    assert v["state"] == "READY", v
    assert v["renditions"] == ["360p 640x360"]
    assert any("720p skipped" in n for n in v["notes"])
    rec = v["attempts"][0]["receipts"]["validation"]
    assert rec["ok"] and abs(rec["variants"][0]["duration_s"] - 5.0) <= 0.5
    grant = svc.playback(oid, job["job_id"])
    token = grant["manifest_url"].split("/")[2]
    assert svc.resolve_play(token, "master.m3u8").read_text().startswith("#EXTM3U")
    assert svc.resolve_play(token, "360p/seg_0000.ts").stat().st_size > 0
    from medianimbus.domain.errors import NotFound

    with pytest.raises(NotFound):
        svc.resolve_play(token, "../../state.db")
    assert svc.store.budget()["reserved"] == 0


def test_silent_input_skips_speech_and_is_ready(svc, owner, media_dir):
    oid, _ = owner
    job = svc.submit_file(oid, media_dir / "silent.mp4", profile="fixed360")
    Worker(svc, log=quiet).run(once=True)
    v = svc.job_view(oid, job["job_id"])
    assert v["state"] == "READY" and v["warnings"] == []
    assert v["attempts"][0]["receipts"]["speech"] == "skipped: silent source"


def test_speech_requested_without_engine_warns_but_publishes(svc, owner, media_dir):
    oid, _ = owner
    pytest.importorskip("pytest")
    try:
        import faster_whisper  # noqa: F401
        pytest.skip("speech engine installed")
    except ImportError:
        pass
    job = svc.submit_file(oid, media_dir / "clip.mp4", speech=True)
    Worker(svc, log=quiet).run(once=True)
    v = svc.job_view(oid, job["job_id"])
    assert v["state"] == "READY_WITH_WARNINGS" and "captions skipped" in v["warnings"][0]


def test_validation_catches_a_broken_bundle(svc, owner, media_dir, tmp_path):
    oid, _ = owner
    job = svc.submit_file(oid, media_dir / "clip.mp4", speech=False)
    Worker(svc, log=quiet).run(once=True)
    art = svc.store.one("SELECT * FROM artifacts WHERE job_id=?", (job["job_id"],))
    bundle = svc.blobs.path(art["bundle_key"])
    recipe = recipe_from_dict(json.loads(svc.store.get_job(job["job_id"])["recipe_json"]))
    copy = tmp_path / "b"
    import shutil

    shutil.copytree(bundle, copy)
    assert media.validate_bundle(copy, recipe, svc.tools)["ok"]
    (copy / "360p" / "seg_0001.ts").write_bytes(b"\x47" + b"\x00" * 100)  # corrupt a segment
    with pytest.raises(UnsupportedMedia):
        media.validate_bundle(copy, recipe, svc.tools)
    (copy / "360p" / "seg_0001.ts").unlink()
    with pytest.raises(UnsupportedMedia, match="missing"):
        media.validate_bundle(copy, recipe, svc.tools)


def test_unsupported_codec_fails_cleanly(svc, owner, tmp_path):
    oid, _ = owner
    bad = tmp_path / "bad.mov"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=10:duration=1",
                    "-c:v", "mpeg4", str(bad)], check=True)
    job = svc.submit_file(oid, bad)
    Worker(svc, log=quiet).run(once=True)
    v = svc.job_view(oid, job["job_id"])
    assert v["state"] == "FAILED" and v["error"]["code"] == "unsupported_codec" and v["published"] is None


def test_crash_before_publish_then_recover(svc, owner, media_dir):
    oid, _ = owner
    job = svc.submit_file(oid, media_dir / "clip.mp4", speech=False)
    env = dict(os.environ, MEDIANIMBUS_LEASE_SECONDS="2", MEDIANIMBUS_HEARTBEAT_SECONDS="0.5",
               PYTHONPATH=os.pathsep.join([str(SRC), os.environ.get("PYTHONPATH", "")]))
    p = subprocess.run([sys.executable, "-m", "medianimbus", "--home", str(svc.settings.home), "worker", "--once",
                        "--fault", "crash_before_publish"], env=env, capture_output=True, text=True)
    assert p.returncode == 137, p.stderr
    v = svc.job_view(oid, job["job_id"])
    assert v["state"] == "PUBLISHING" and v["published"] is None
    time.sleep(2.2)
    Worker(svc, log=quiet).run(once=True)
    v = svc.job_view(oid, job["job_id"])
    assert v["state"] == "READY" and v["attempt"] == 2 and v["published"]["attempt"] == 2
    assert [a["state"] for a in v["attempts"]] == ["LOST", "SUCCEEDED"]
    assert not list(svc.blobs.root.glob(f"staging/{job['job_id']}/*/*"))  # no leftovers


def test_cancel_during_encoding_stops_ffmpeg(svc, owner, tmp_path):
    oid, _ = owner
    from medianimbus.fixtures import make_test_pattern

    long_clip = make_test_pattern(tmp_path / "long.mp4", seconds=60, size="1280x720")
    job = svc.submit_file(oid, long_clip, speech=False)
    w = Worker(svc, log=quiet)
    t = threading.Thread(target=w.run, kwargs={"once": True})
    t.start()
    for _ in range(200):
        if svc.store.get_job(job["job_id"])["state"] == "ENCODING":
            break
        time.sleep(0.05)
    svc.cancel(oid, job["job_id"])
    t.join(30)
    v = svc.job_view(oid, job["job_id"])
    assert v["state"] == "CANCELED" and v["attempts"][0]["state"] == "CANCELED"
    assert svc.store.budget()["reserved"] == 0
