# Benchmarks

`scripts/bench.py` measures one machine with real FFmpeg. The numbers describe that machine, not targets.

```bash
pip install -e ".[dev,bench]"
python scripts/bench.py --out docs          # writes docs/benchmarks.json and docs/images/bench-*.png
python scripts/bench.py --out /tmp/b --quick  # CI smoke run
```

## What it measures

1. **Job wall time** from probe to publish (encode, validation, quality gate included) for generated test patterns
   of 3, 6, 12 and 24 seconds, with the `fixed360` ladder (360p only) and the `standard` ladder (360p + 720p from a
   720p source).
2. **API latency** (p50 and p95, 200 requests each) for the main read routes through the in-process ASGI client.
3. **Cost**: the admission estimate next to the measured compute (wall time x the rate card's worker rate).

## Results (4 vCPU Linux container, Python 3.13, FFmpeg 6.1.1)

| Source | 360p only | 360p + 720p | SSIM (worst rendition) |
| --- | --- | --- | --- |
| 3 s | 1.29 s | 3.25 s | 0.993 |
| 6 s | 1.97 s | 5.30 s | 0.993 |
| 12 s | 2.87 s | 8.59 s | 0.993 |
| 24 s | 5.08 s | 14.88 s | 0.993 |

| Route | p50 | p95 |
| --- | --- | --- |
| `GET /v1/jobs` | 20.1 ms | 25.5 ms |
| `GET /v1/jobs/{id}` | 7.7 ms | 10.1 ms |
| `GET /v1/jobs/{id}/events` | 6.6 ms | 8.8 ms |
| `GET /v1/jobs/{id}/cost` | 7.2 ms | 8.6 ms |
| `POST /v1/jobs/{id}/playback` | 7.9 ms | 10.4 ms |

![Job time](images/bench-job-time.png)
![API latency](images/bench-api-latency.png)
![Cost](images/bench-cost.png)

## Reading the numbers

- The 720p ladder costs about three times the 360p ladder: two encodes plus SSIM and PSNR on a larger frame.
- The quality gate decodes and compares every rendition against the source, so it grows with resolution and length.
  Turn it off with `MEDIANIMBUS_QUALITY_CHECKS=0` only for experiments.
- `GET /v1/jobs` is slower than the single-job routes because it returns a page of up to 50 jobs with their
  details.
- The estimate is far above the measured compute by design: the card's real-time factors (0.6 for 360p, 1.4 for
  720p) assume a smaller cloud worker, and the estimate also covers storage, requests, orchestration and CDN.
