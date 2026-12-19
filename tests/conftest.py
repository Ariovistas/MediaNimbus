import shutil
from pathlib import Path

import pytest

from medianimbus.config import load_settings
from medianimbus.fixtures import make_test_pattern
from medianimbus.service import MediaNimbus

HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
needs_ffmpeg = pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg not installed")


@pytest.fixture(scope="session")
def media_dir(tmp_path_factory) -> Path:
    d = tmp_path_factory.mktemp("media")
    if HAS_FFMPEG:
        make_test_pattern(d / "clip.mp4", seconds=5, size="640x360")
        make_test_pattern(d / "silent.mp4", seconds=3, size="320x240", audio=False)
    return d


@pytest.fixture
def svc(tmp_path) -> MediaNimbus:
    return MediaNimbus(load_settings(tmp_path / "home", lease_seconds=5.0, heartbeat_seconds=0.5))


@pytest.fixture
def owner(svc):
    oid, token = svc.create_owner("alice")
    return oid, token
