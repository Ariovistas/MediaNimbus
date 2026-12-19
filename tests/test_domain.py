from decimal import Decimal

import pytest

from medianimbus.domain import cost
from medianimbus.domain.errors import Conflict, UnsupportedMedia
from medianimbus.domain.recipe import check_eligibility, plan_renditions
from medianimbus.domain.states import JobState as S
from medianimbus.domain.states import check_transition

PROBE = {
    "format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration_s": 12.0, "video_codec": "h264", "pix_fmt": "yuv420p",
    "width": 1920, "height": 1080, "sample_aspect_ratio": "1", "rotation": 0, "fps": "30000/1001", "audio_codec": "aac",
}


def test_allowed_and_forbidden_transitions():
    assert check_transition(S.QUEUED, S.PROBING) == S.PROBING
    assert check_transition(S.PUBLISHING, S.READY) == S.READY
    with pytest.raises(Conflict):
        check_transition(S.QUEUED, S.READY)  # cannot skip validation and publication
    with pytest.raises(Conflict):
        check_transition(S.CANCEL_REQUESTED, S.PUBLISHING)
    with pytest.raises(Conflict):
        check_transition(S.DELETED, S.QUEUED)


def test_planner_ladder_and_gop():
    r = plan_renditions(PROBE, "standard")
    assert [(x.name, x.width, x.height) for x in r.renditions] == [("360p", 640, 360), ("720p", 1280, 720)]
    assert r.gop_frames == 120  # 4 s at 29.97 fps
    assert r.hash == plan_renditions(dict(PROBE), "standard").hash  # deterministic


def test_planner_never_upscales_and_handles_portrait_and_rotation():
    small = PROBE | {"width": 480, "height": 270}
    r = plan_renditions(small)
    assert [(x.width, x.height) for x in r.renditions] == [(480, 270)]
    assert any("below 360" in n for n in r.notes)
    portrait = PROBE | {"width": 1080, "height": 1920}
    assert [(x.width, x.height) for x in plan_renditions(portrait).renditions] == [(360, 640), (720, 1280)]
    rotated = PROBE | {"rotation": -90}
    assert plan_renditions(rotated).renditions[0].height == 640


def test_planner_applies_sample_aspect_ratio():
    anamorphic = PROBE | {"width": 1440, "height": 1080, "sample_aspect_ratio": "4/3"}
    assert plan_renditions(anamorphic).renditions[0].width == 640


@pytest.mark.parametrize(
    "change,code",
    [
        ({"video_codec": "hevc"}, "unsupported_codec"),
        ({"pix_fmt": "yuv420p10le"}, "unsupported_pixel_format"),
        ({"duration_s": 900}, "too_long"),
        ({"width": 3840, "height": 2160}, "too_many_pixels"),
        ({"fps": "120/1"}, "unsupported_frame_rate"),
        ({"audio_codec": "opus"}, "unsupported_audio"),
        ({"format_name": "matroska,webm"}, "unsupported_container"),
    ],
)
def test_eligibility_rejections(change, code):
    with pytest.raises(UnsupportedMedia) as e:
        check_eligibility(PROBE | change, 1000)
    assert e.value.code == code


def test_silent_source_is_supported_with_a_note():
    notes = check_eligibility(PROBE | {"audio_codec": None}, 1000)
    assert notes and "no audio" in notes[0]
    assert plan_renditions(PROBE | {"audio_codec": None}).renditions[0].audio_kbps is None


def test_cost_estimate_is_decimal_and_admission_rules():
    e = cost.estimate_job(60, ["360p", "720p"])
    assert isinstance(e.total, Decimal) and e.total == sum(e.components())
    assert cost.admit(Decimal("1"), Decimal("0.5"), 0, 10, Decimal("0.4"))[0]
    assert not cost.admit(Decimal("1"), Decimal("0.7"), 0, 10, Decimal("0.4"))[0]
    assert not cost.admit(Decimal("1"), Decimal("0"), 10, 10, Decimal("0.01"))[0]
