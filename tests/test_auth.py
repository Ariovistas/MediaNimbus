"""MN-C001 identity: signed access tokens, scopes, dev identity rules, audited refusals."""

import base64
import json
import time

import pytest
from fastapi.testclient import TestClient

from medianimbus import auth
from medianimbus.api import create_app
from medianimbus.config import load_settings
from medianimbus.service import MediaNimbus

KEY = b"test-only-signing-key-not-a-secret-0123456789"


def _tok(**over):
    claims = {"iss": "iss-a", "aud": "aud-a", "sub": "user-1", "exp": time.time() + 60, "nbf": time.time() - 1,
              "token_use": "access", "scope": "media.read media.write"}
    claims.update(over)
    return auth.encode_jwt({k: v for k, v in claims.items() if v is not None}, KEY)


def _verify(t, **kw):
    return auth.verify_jwt(t, KEY, issuer="iss-a", audience="aud-a", **kw)


def test_valid_token_and_scopes():
    claims = _verify(_tok())
    assert claims["sub"] == "user-1"
    assert auth.scopes_of(claims) == {"media.read", "media.write"}
    assert auth.scopes_of({"scope": "media.read admin.everything"}) == {"media.read"}


@pytest.mark.parametrize(
    ("token_factory", "reason"),
    [
        (lambda: "not-a-jwt", "malformed_token"),
        (lambda: _tok(exp=time.time() - 120), "expired"),
        (lambda: _tok(nbf=time.time() + 600), "not_yet_valid"),
        (lambda: _tok(iss="someone-else"), "wrong_issuer"),
        (lambda: _tok(aud="other-api"), "wrong_audience"),
        (lambda: _tok(token_use="id"), "not_an_access_token"),
        (lambda: _tok(sub=""), "missing_subject"),
        (lambda: _tok(exp=None), "missing_expiry"),
    ],
)
def test_refusal_reasons(token_factory, reason):
    with pytest.raises(auth.Denied) as e:
        _verify(token_factory())
    assert e.value.reason == reason
    assert e.value.status == 401


def test_signature_and_algorithm_attacks():
    good = _tok()
    h, c, s = good.split(".")
    forged_claims = base64.urlsafe_b64encode(json.dumps({"sub": "admin"}).encode()).decode().rstrip("=")
    with pytest.raises(auth.Denied) as e:
        _verify(f"{h}.{forged_claims}.{s}")
    assert e.value.reason == "bad_signature"
    none_header = base64.urlsafe_b64encode(json.dumps({"alg": "none"}).encode()).decode().rstrip("=")
    with pytest.raises(auth.Denied) as e:
        _verify(f"{none_header}.{c}.")
    assert e.value.reason == "unsupported_algorithm"
    with pytest.raises(auth.Denied):
        auth.verify_jwt(good, b"another-key", issuer="iss-a", audience="aud-a")


def test_audience_list_and_clock_skew():
    assert _verify(_tok(aud=["x", "aud-a"]))
    assert _verify(_tok(exp=time.time() - 10))  # inside the 30 s skew allowance


def test_service_maps_identity_to_one_owner(svc):
    oid, _ = svc.create_owner("alice")
    t1 = svc.issue_token(oid)
    t2 = svc.issue_token(oid, scopes={"media.read"})
    p1, p2 = svc.principal(t1), svc.principal(t2)
    assert p1.owner_id == p2.owner_id == oid
    assert p1.kind == "jwt" and p2.scopes == {"media.read"}
    with pytest.raises(auth.Forbidden):
        svc.principal(t2, auth.WRITE)


def test_first_sign_in_creates_owner_and_is_stable(svc):
    token = auth.issue_access_token(svc.issuer_key, issuer=svc.settings.jwt_issuer, audience=svc.settings.jwt_audience,
                                    subject="cognito-sub-123")
    a = svc.principal(token).owner_id
    b = svc.principal(token).owner_id
    assert a == b
    assert svc.store.one("SELECT COUNT(*) AS n FROM identities WHERE subject='cognito-sub-123'")["n"] == 1


def test_unknown_scope_cannot_be_issued(svc):
    oid, _ = svc.create_owner("alice")
    with pytest.raises(Exception, match="unknown scope"):
        svc.issue_token(oid, scopes={"media.admin"})


def test_disabled_owner_is_refused_for_both_token_kinds(svc):
    oid, dev = svc.create_owner("alice")
    jwt = svc.issue_token(oid)
    svc.set_owner_disabled(oid, True)
    for t in (dev, jwt):
        with pytest.raises(auth.Denied) as e:
            svc.principal(t)
        assert e.value.reason == "owner_disabled"
    svc.set_owner_disabled(oid, False)
    assert svc.principal(dev).owner_id == oid


def test_refusals_are_audited_without_the_token(svc):
    with pytest.raises(auth.Denied):
        svc.principal("mn_definitely-not-a-real-token-value")
    rows = svc.store.query("SELECT * FROM audit WHERE action='authenticate'")
    assert rows and rows[-1]["reason"] == "unknown_token" and rows[-1]["result"] == "denied"
    dump = json.dumps([dict(r) for r in rows])
    assert "definitely-not" not in dump


def test_cloud_profile_refuses_dev_identity(tmp_path):
    with pytest.raises(ValueError):
        load_settings(tmp_path, profile="cloud", allow_dev_identity=True)
    cloud = MediaNimbus(load_settings(tmp_path, profile="cloud", allow_dev_identity=False))
    oid, dev = cloud.create_owner("bob")
    with pytest.raises(auth.Denied) as e:
        cloud.principal(dev)
    assert e.value.reason == "dev_identity_disabled"
    assert cloud.principal(cloud.issue_token(oid)).owner_id == oid


def test_api_scopes_and_bearer_jwt(svc):
    oid, _ = svc.create_owner("alice")
    ro = svc.issue_token(oid, scopes={"media.read"})
    http = TestClient(create_app(svc.settings, svc))
    h = {"Authorization": f"Bearer {ro}"}
    assert http.get("/v1/jobs", headers=h).status_code == 200
    r = http.post("/v1/uploads", headers=h, json={"filename": "a.mp4", "size": 10, "sha256": "0" * 64})
    assert r.status_code == 403 and r.json()["code"] == "missing_scope"
    me = http.get("/v1/me", headers=h).json()
    assert me["kind"] == "jwt" and me["scopes"] == ["media.read"]
    bad = http.get("/v1/jobs", headers={"Authorization": "Bearer eyJhbGciOiJub25lIn0.e30."})
    assert bad.status_code == 401
