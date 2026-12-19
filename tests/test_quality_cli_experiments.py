"""MN-C008 quality gate, the CLI surface, and a fast subset of the plan experiments."""

import json

import pytest

from medianimbus import quality
from medianimbus.cli import main
from medianimbus.domain.errors import UnsupportedMedia
from medianimbus.domain.recipe import recipe_from_dict
from medianimbus.experiments import EXPERIMENTS, run_all
from medianimbus.worker import Worker

from .conftest import needs_ffmpeg

quiet = lambda *_: None  # noqa: E731


@pytest.fixture
def ready_job(svc, owner, media_dir):
    oid, _ = owner
    job = svc.submit_file(oid, media_dir / "clip.mp4", profile="fixed360", speech=False)
    Worker(svc, log=quiet).run(once=True)
    j = svc.store.one("SELECT * FROM jobs WHERE id=?", (job["job_id"],))
    art = svc.store.one("SELECT * FROM artifacts WHERE job_id=?", (job["job_id"],))
    return svc, oid, j, svc.blobs.path(art["bundle_key"]), media_dir / "clip.mp4"


@needs_ffmpeg
def test_quality_receipt_recorded_on_attempt(ready_job):
    svc, oid, j, _bundle, _src = ready_job
    rec = svc.job_view(oid, j["id"])["attempts"][0]["receipts"]["quality"]
    v = rec["variants"]["360p"]
    assert rec["ok"] and rec["segment_boundaries_aligned"]
    assert v["keyframe_starts"] == v["segments"]
    assert v["objective"]["ssim"] >= 0.92 and v["av_start_skew_ms"] <= 100


@needs_ffmpeg
def test_quality_floor_fails_closed(ready_job):
    svc, _oid, j, bundle, src = ready_job
    recipe = recipe_from_dict(json.loads(j["recipe_json"]))
    with pytest.raises(UnsupportedMedia) as e:
        quality.check_parity(bundle, recipe, src, svc.tools, min_ssim=0.9999, warn_ssim=0.99999)
    assert e.value.code == "validation_failed"
    warn = quality.check_parity(bundle, recipe, src, svc.tools, min_ssim=0.5, warn_ssim=0.99999)
    assert warn["warnings"] and "review visually" in warn["warnings"][0]


@needs_ffmpeg
def test_quality_detects_non_keyframe_segment(ready_job, tmp_path):
    import shutil

    svc, _oid, j, bundle, src = ready_job
    recipe = recipe_from_dict(json.loads(j["recipe_json"]))
    copy = tmp_path / "bundle"
    shutil.copytree(bundle, copy)
    seg = sorted((copy / "360p").glob("seg_*.ts"))[1]
    seg.write_bytes(seg.read_bytes()[188 * 40:])  # chop the leading packets (and its keyframe)
    with pytest.raises(UnsupportedMedia):
        quality.check_parity(copy, recipe, src, svc.tools, objective=False)


def test_cli_token_owner_admission_sweep(tmp_path, capsys):
    home = str(tmp_path / "home")
    assert main(["--home", home, "init"]) == 0
    assert main(["--home", home, "token", "--scopes", "media.read", "--ttl", "60"]) == 0
    tok = capsys.readouterr().out.strip().splitlines()[-1]
    assert tok.startswith("ey") and tok.count(".") == 2
    assert main(["--home", home, "owner", "disable", "demo"]) == 0
    assert main(["--home", home, "owner", "enable", "demo"]) == 0
    assert main(["--home", home, "owner", "disable", "nobody"]) == 2
    assert main(["--home", home, "admission", "off"]) == 0
    assert '"admission_enabled": false' in capsys.readouterr().out
    assert main(["--home", home, "sweep", "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["dry_run"] is True
    assert main(["--home", home, "reconcile"]) == 0


def test_cli_events_replay(tmp_path, capsys):
    from medianimbus.intake import s3_event

    f = tmp_path / "events.json"
    f.write_text(json.dumps({"Records": [s3_event("medianimbus-input", "input/x/y/v/source", "1"), {"bad": 1}]}))
    assert main(["--home", str(tmp_path / "h"), "events", str(f)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [o["outcome"] for o in out] == ["ignored_unknown_object", "quarantined"]


def test_experiment_registry_covers_the_plan():
    assert sorted(EXPERIMENTS) == [f"E0{i}" for i in range(1, 9)]


@pytest.mark.parametrize("eid", ["E01", "E07", "E08"])
def test_fast_experiments_pass(tmp_path, eid):
    assert run_all(tmp_path, only=eid) == 0
    res = json.loads((tmp_path / f"{eid}.json").read_text())
    assert res["passed"] is True, res
    assert all(res["checks"].values())
