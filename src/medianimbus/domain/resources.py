"""Scratch reservation and resource ceilings (MN-C007, plan S04 / MEDIA ENGINEERING).

Before an attempt encodes anything it reserves scratch space:
``(source + estimated outputs + extracted audio + container overhead) x safety factor``.
If that exceeds the configured ceiling, or the free disk, the attempt fails closed
with ``scratch_insufficient`` instead of filling the disk halfway through.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

from .errors import UnsupportedMedia

SAFETY_FACTOR = 2
CONTAINER_OVERHEAD = 0.08  # MPEG-TS packetisation and playlists, as a fraction of payload
KBPS = {"360p": 900 + 96, "720p": 2500 + 128}


@dataclass(frozen=True)
class ScratchPlan:
    source_bytes: int
    output_bytes: int
    audio_bytes: int
    overhead_bytes: int
    reserved_bytes: int

    def to_dict(self) -> dict:
        return dict(self.__dict__)


def plan_scratch(source_bytes: int, duration_s: float, renditions: list[str], has_audio: bool) -> ScratchPlan:
    out = int(sum(KBPS.get(r, 2000) * 1000 / 8 * duration_s for r in renditions))
    audio = int(16000 * 2 * duration_s) if has_audio else 0  # 16 kHz mono s16 for speech
    overhead = int((source_bytes + out) * CONTAINER_OVERHEAD)
    reserved = (source_bytes + out + audio + overhead) * SAFETY_FACTOR
    return ScratchPlan(source_bytes, out, audio, overhead, reserved)


def check_scratch(plan: ScratchPlan, limit_bytes: int, scratch_dir: Path | None = None) -> dict:
    if plan.reserved_bytes > limit_bytes:
        raise UnsupportedMedia(
            f"needs {plan.reserved_bytes:,} bytes of scratch; the per-attempt ceiling is {limit_bytes:,}",
            code="scratch_insufficient",
        )
    free = None
    if scratch_dir is not None:
        scratch_dir.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(scratch_dir).free
        if plan.reserved_bytes > free:
            raise UnsupportedMedia(
                f"needs {plan.reserved_bytes:,} bytes of scratch; only {free:,} free", code="scratch_insufficient"
            )
    return plan.to_dict() | {"limit_bytes": limit_bytes, "free_bytes": free}
