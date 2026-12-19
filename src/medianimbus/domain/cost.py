"""Cost estimation, rate cards and budget admission (MN-C015).

All money is ``Decimal``. Rate cards are versioned JSON files in
``medianimbus/ratecards/``; each estimate records the card's content hash so a
later reader knows exactly which rates produced it. The cards are ILLUSTRATIVE:
shaped like the AWS services in the cloud design, not a quote.

E_job = compute + storage + requests + orchestration + speech + model + CDN, plus a
contingency percentage (plan S04 / COST & OPERATIONS). No free tier is assumed.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from dataclasses import dataclass, fields
from decimal import ROUND_HALF_UP, Decimal
from functools import lru_cache
from pathlib import Path

from .errors import Conflict

CARDS_DIR = Path(__file__).resolve().parents[1] / "ratecards"
CENT = Decimal("0.000001")


@lru_cache(maxsize=16)
def _load(name: str) -> str:
    path = CARDS_DIR / f"{name}.json"
    if not path.is_file() or path.parent != CARDS_DIR:
        raise Conflict(f"rate card {name!r} not found", code="rate_card_missing")
    return path.read_text()


def load_rate_card(name: str = "local-illustrative") -> dict:
    return json.loads(_load(name))


def available_rate_cards() -> list[str]:
    return sorted(p.stem for p in CARDS_DIR.glob("*.json"))


RATE_CARD = load_rate_card("local-illustrative")


def rate_card_hash(card: dict | None = None) -> str:
    card = RATE_CARD if card is None else card
    return "sha256:" + hashlib.sha256(json.dumps(card, sort_keys=True).encode()).hexdigest()[:16]


def check_rate_card(card: dict, *, region: str | None = None, today: dt.date | None = None) -> None:
    """Refuse a stale card or one priced for another region (plan T15B)."""
    today = today or dt.date.today()
    for key in ("name", "currency", "as_of", "valid_until", "region"):
        if not card.get(key):
            raise Conflict(f"rate card is missing {key!r}", code="rate_card_invalid")
    if dt.date.fromisoformat(card["valid_until"]) < today:
        raise Conflict(f"rate card {card['name']} expired on {card['valid_until']}", code="rate_card_stale")
    if region is not None and card["region"] != region:
        raise Conflict(f"rate card is for {card['region']}, deployment region is {region}", code="rate_card_region")


@dataclass(frozen=True)
class Estimate:
    compute: Decimal
    storage: Decimal
    requests: Decimal
    orchestration: Decimal
    speech: Decimal
    model: Decimal
    cdn: Decimal
    contingency: Decimal
    total: Decimal

    def to_dict(self) -> dict:
        return {f.name: str(getattr(self, f.name)) for f in fields(self)}

    def components(self) -> list[Decimal]:
        return [getattr(self, f.name) for f in fields(self) if f.name != "total"]


def _q(v: Decimal) -> Decimal:
    return v.quantize(CENT, rounding=ROUND_HALF_UP)


def _per_hour(card: dict) -> Decimal:
    return Decimal(card["worker_vcpu"]) * Decimal(card["fargate_vcpu_hour"]) + Decimal(card["worker_gb"]) * Decimal(
        card["fargate_gb_hour"]
    )


def estimate_job(
    duration_s: float,
    renditions: list[str],
    *,
    output_mb: float | None = None,
    speech: bool = False,
    summary_tokens: tuple[int, int] = (0, 0),
    card: dict | None = None,
) -> Estimate:
    card = RATE_CARD if card is None else card
    dur = Decimal(str(duration_s))
    encode_s = sum(dur * Decimal(card.get(f"encode_rtf_{r}", "1.0")) for r in renditions) + Decimal(20)  # +probe/startup
    compute = _per_hour(card) * encode_s / Decimal(3600)
    if output_mb is None:
        kbps = {"360p": 1000, "720p": 2650}
        output_mb = float(sum(Decimal(kbps.get(r, 1500)) * dur / Decimal(8 * 1024) for r in renditions))
    gb = Decimal(str(output_mb)) / Decimal(1024)
    storage = gb * Decimal(card["s3_gb_month"])
    segments = sum(int(duration_s // 4) + 2 for _ in renditions) + 4
    requests = Decimal(segments) * Decimal(card["s3_put_per_1000"]) / Decimal(1000)
    orchestration = (
        Decimal(card.get("transitions_per_job", "0")) * Decimal(card.get("sfn_per_1000_transitions", "0")) / 1000
    )
    speech_cost = dur / Decimal(60) * Decimal(card["transcribe_per_minute"]) if speech else Decimal(0)
    tin, tout = summary_tokens
    model = Decimal(tin) / 1000 * Decimal(card.get("model_per_1000_input_tokens", "0")) + Decimal(
        tout
    ) / 1000 * Decimal(card.get("model_per_1000_output_tokens", "0"))
    cdn = gb * Decimal(card.get("playback_views_per_job", "0")) * Decimal(card.get("cdn_gb", "0"))
    subtotal = compute + storage + requests + orchestration + speech_cost + model + cdn
    contingency = subtotal * Decimal(card.get("contingency_pct", "0")) / 100
    parts = [_q(x) for x in (compute, storage, requests, orchestration, speech_cost, model, cdn, contingency)]
    return Estimate(*parts, total=sum(parts, Decimal(0)))


def measured_compute(wall_seconds: float, card: dict | None = None) -> Decimal:
    card = RATE_CARD if card is None else card
    return _q(_per_hour(card) * Decimal(str(wall_seconds)) / Decimal(3600))


def admit(cap: Decimal, reserved: Decimal, admitted_jobs: int, max_jobs: int, estimate: Decimal) -> tuple[bool, str]:
    """Pure admission rule: both the money cap and the job count must hold."""
    if admitted_jobs >= max_jobs:
        return False, f"job cap reached ({admitted_jobs}/{max_jobs} admitted in this environment)"
    if reserved + estimate > cap:
        return False, f"budget cap {cap} would be exceeded (reserved {reserved} + estimate {estimate})"
    return True, "admitted"
