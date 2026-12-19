# ADR 0003: Independent quality gate before publication

**Status:** accepted (2026-12-18)

## Context
FFmpeg can exit 0 and still produce output that is truncated, misaligned or visibly broken. The plan asks that
nothing is published on the encoder's word alone.

## Decision
After encoding, a separate step decodes every rendition, counts frames, compares durations with the source, checks
that each segment starts on a keyframe and that segment boundaries line up across renditions, measures A/V start
skew, and computes SSIM and PSNR against the source. SSIM below 0.80 fails the job; below 0.92 publishes with a
warning (`READY_WITH_WARNINGS`).

## Consequences
- Truncated and pathological inputs fail closed with the measured numbers (E02 keeps full-frame noise as a known
  refusal).
- It costs extra decode time, which grows with resolution and length (see the benchmarks). It can be disabled with
  `MEDIANIMBUS_QUALITY_CHECKS=0` for experiments only.
