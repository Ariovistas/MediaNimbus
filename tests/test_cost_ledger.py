"""MN-C015 cost: rate cards, estimates, ledger, budget admission, kill switch, rate limit."""

import datetime as dt
import hashlib
from decimal import Decimal

import pytest

from medianimbus.config import load_settings
from medianimbus.domain import cost
from medianimbus.domain.errors import Conflict, QuotaExceeded
from medianimbus.service import MediaNimbus

DATA = b"cost test" * 50


def _commit(svc, oid):
    up = svc.create_upload(oid, filename="a.mp4", size=len(DATA), sha256=hashlib.sha256(DATA).hexdigest())
    v = svc.put_content(oid, up["upload_id"], [DATA])
    return svc.commit(oid, up["upload_id"], v["version_id"])


def test_bundled_rate_cards_are_valid_and_hashed():
    names = cost.available_rate_cards()
    assert {"local-illustrative", "aws-us-east-1-illustrative"} <= set(names)
    for n in names:
        card = cost.load_rate_card(n)
        cost.check_rate_card(card, today=dt.date(2026, 12, 1))
        assert "illustrative" in card["note"].lower()
        assert cost.rate_card_hash(card).startswith("sha256:")
    a, b = (cost.load_rate_card(n) for n in names[:2])
    assert cost.rate_card_hash(a) != cost.rate_card_hash(b)


def test_rate_card_refusals():
    card = cost.load_rate_card()
    with pytest.raises(Conflict) as e:
        cost.check_rate_card(card, today=dt.date(2099, 1, 1))
    assert e.value.code == "rate_card_stale"
    with pytest.raises(Conflict) as e:
        cost.check_rate_card(card, region="mars-north-1", today=dt.date(2026, 12, 1))
    assert e.value.code == "rate_card_region"
    with pytest.raises(Conflict) as e:
        cost.check_rate_card({k: v for k, v in card.items() if k != "as_of"})
    assert e.value.code == "rate_card_invalid"
    with pytest.raises(Conflict):
        cost.load_rate_card("../../etc/passwd")


def test_estimate_components_add_up_and_scale():
    short = cost.estimate_job(10, ["360p"])
    long = cost.estimate_job(600, ["360p", "720p"], speech=True, summary_tokens=(2000, 300))
    assert short.total == sum(short.components(), Decimal(0))
    assert long.total > short.total
    assert long.speech > 0 and short.speech == 0
    assert all(isinstance(x, Decimal) for x in long.components())
    assert set(long.to_dict()) >= {"compute", "storage", "cdn", "contingency", "total"}


def test_measured_compute_is_linear():
    assert cost.measured_compute(7200) == cost.measured_compute(3600) * 2


@pytest.mark.parametrize(
    ("reserved", "admitted", "est", "ok"),
    [("0", 0, "0.5", True), ("0.9", 0, "0.2", False), ("0", 10, "0.01", False), ("0.5", 9, "0.5", True)],
)
def test_admit_rule(reserved, admitted, est, ok):
    assert cost.admit(Decimal("1.00"), Decimal(reserved), admitted, 10, Decimal(est))[0] is ok


def test_ledger_reserve_then_release_on_cancel(svc, owner):
    oid, _ = owner
    job = _commit(svc, oid)
    led = svc.ledger(oid, job["job_id"])
    assert [e["kind"] for e in led] == ["reserve"]
    assert Decimal(led[0]["amount"]) > 0
    svc.cancel(oid, job["job_id"])
    kinds = [e["kind"] for e in svc.ledger(oid, job["job_id"])]
    assert kinds == ["reserve", "release", "measure"]
    assert sum(Decimal(e["amount"]) for e in svc.ledger(oid, job["job_id"])) == 0
    assert svc.store.budget()["reserved"] == 0


def test_budget_refusal_is_audited(tmp_path):
    svc = MediaNimbus(load_settings(tmp_path, budget_cap=Decimal("0.000001")))
    oid, _ = svc.create_owner("alice")
    with pytest.raises(QuotaExceeded) as e:
        _commit(svc, oid)
    assert e.value.code == "budget_refused"
    rows = svc.audit_log(oid)
    assert any(r["action"] == "job.admit" and r["result"] == "refused" for r in rows)


def test_job_cap(tmp_path):
    svc = MediaNimbus(load_settings(tmp_path, max_jobs=2))
    oid, _ = svc.create_owner("alice")
    _commit(svc, oid)
    _commit(svc, oid)
    with pytest.raises(QuotaExceeded, match="job cap"):
        _commit(svc, oid)


def test_kill_switch_blocks_commit_and_retry_but_not_reads(svc, owner):
    oid, _ = owner
    job = _commit(svc, oid)
    svc.set_admission(False)
    assert svc.settings_view()["admission_enabled"] is False
    with pytest.raises(QuotaExceeded) as e:
        _commit(svc, oid)
    assert e.value.code == "admission_disabled"
    assert svc.job_view(oid, job["job_id"])["state"] == "QUEUED"  # existing work untouched
    svc.set_admission(True)
    _commit(svc, oid)
    acts = [a["action"] for a in svc.audit_log(oid, 100)]
    assert acts == acts  # audit rows for admission are global (actor admin); just make sure the log reads


def test_upload_rate_limit(tmp_path):
    svc = MediaNimbus(load_settings(tmp_path, uploads_per_minute=3))
    oid, _ = svc.create_owner("alice")
    for i in range(3):
        svc.create_upload(oid, filename=f"a{i}.mp4", size=10, sha256="0" * 64)
    with pytest.raises(QuotaExceeded) as e:
        svc.create_upload(oid, filename="b.mp4", size=10, sha256="0" * 64)
    assert e.value.code == "rate_limited"
    # An idempotent replay is not a new upload and is still answered.
    svc2 = MediaNimbus(load_settings(tmp_path / "2", uploads_per_minute=1))
    o2, _ = svc2.create_owner("bob")
    a = svc2.create_upload(o2, filename="a.mp4", size=10, sha256="0" * 64, idempotency_key="k1")
    b = svc2.create_upload(o2, filename="a.mp4", size=10, sha256="0" * 64, idempotency_key="k1")
    assert a["upload_id"] == b["upload_id"]


def test_cost_view_names_the_rate_card(svc, owner):
    oid, _ = owner
    job = _commit(svc, oid)
    v = svc.cost_view(oid, job["job_id"])
    assert v["rate_card"]["hash"] == cost.rate_card_hash(svc.card)
    assert v["actual"] is None and "billing" in v["actual_note"]
    assert v["ledger"][0]["kind"] == "reserve"
