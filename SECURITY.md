# Security

MediaNimbus is a portfolio project that runs on your own machine. It has not had an external security review.
Please report problems through the repository's issue tracker, or privately through GitHub's
"Report a vulnerability" button if it is enabled on the repository.

## What is protected, and how

| Concern | Control |
| --- | --- |
| Exposure | The server binds to `127.0.0.1` by default; compose publishes the port on `127.0.0.1` only. |
| Identity | HS256 JWTs from a local issuer (issuer, audience, expiry and scope checks). Dev `mn_` tokens are stored only as SHA-256 hashes, live in a file created with mode 0600, and are refused in the `cloud` profile. |
| Authorization | `media.read` / `media.write` scopes per route; every job lookup is scoped to its owner and answers 404 for anyone else; turning admission off needs an admin outside the local profile. |
| Sign-in link | The dashboard token travels in the URL fragment (never sent to a server), moves into tab storage and is removed from the address bar. |
| Browser | Strict content security policy (`script-src 'self'`, no inline scripts, no third-party CDNs); hls.js is bundled. |
| Media tools | FFmpeg and ffprobe run with a `file`-only protocol whitelist, arguments built from the recipe (no user flags), timeouts, scratch-space reservation and a cancellation check. Playlists that reference remote URLs, absolute paths or `..` are rejected. |
| Source integrity | Uploads must match their declared size and SHA-256; source versions are immutable; a changed source is refused. |
| Publication | Only the current attempt (fence token) can publish, with one compare-and-swap; nothing partial is ever visible. |
| Playback | HMAC-signed, expiring grants re-checked against the current published pointer on every request; only files in the validated manifest are served, so deleting a job revokes access at once. |
| Models | Transcripts are untrusted input: no tools, JSON-only output, and every claim must cite existing caption cues or it is dropped. Instruction-like caption text is treated as content (experiment E08). |
| Spend | Budget and job caps at admission, a kill switch, an upload rate limit, rate cards that expire. |
| Containers | Non-root user (uid 10001), read-only root filesystem, `no-new-privileges`, health check. |
| Infrastructure | Terraform defaults to `deploy = false`; `scripts/check_iac.py` refuses public buckets, missing encryption, `s3:*` grants, account ids and access keys in code. |

## Secrets in this repository

There are none. The MinIO user and password in `docker-compose.yml` and the values in tests are fixed local
placeholders for throwaway containers and test runs. The JWT and grant signing keys are generated per data
directory on first start (mode 0600) and are never committed (`.medianimbus/` is ignored). Keep that directory
private; deleting the key files invalidates every token and grant.

## Media

Only process media you have the rights to. The repository contains generated test media only; the demo and tests
create their own clips, including synthetic speech from FFmpeg's built-in voice.
