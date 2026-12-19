"""Durable local worker (stand-in for the SQS dispatcher + Step Functions + Fargate task).

One claimed outbox intent = one fenced attempt. A heartbeat thread extends the
lease and notices cancellation. Every state write is fenced, so a worker that
lost its lease (crashed, paused, superseded) can never publish.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import threading
import time
from dataclasses import replace
from pathlib import Path

from . import captions as cap
from . import media, quality, speech
from .blobs import sha256_file
from .domain import cost
from .domain.errors import Conflict, FencedOut, MediaNimbusError, UnsupportedMedia
from .domain.recipe import check_eligibility, plan_renditions
from .domain.resources import check_scratch, plan_scratch
from .domain.states import JobState
from .service import MediaNimbus
from .telemetry import trace_var

S = JobState


class _Heartbeat(threading.Thread):
    def __init__(self, svc: MediaNimbus, job_id: str, n: int, fence: str):
        super().__init__(daemon=True)
        self.svc, self.job_id, self.n, self.fence = svc, job_id, n, fence
        self.stop_event = threading.Event()
        self.cancel = False
        self.lost = False

    def run(self) -> None:
        s = self.svc.settings
        while not self.stop_event.wait(s.heartbeat_seconds):
            try:
                state = self.svc.store.heartbeat(self.job_id, self.n, self.fence, s.lease_seconds)
                if state == S.CANCEL_REQUESTED.value:
                    self.cancel = True
            except FencedOut:
                self.lost = True
                return
            except Exception:
                continue  # transient (e.g. database busy); the lease still has headroom


class Worker:
    def __init__(self, svc: MediaNimbus, worker_id: str | None = None, fault: str | None = None, log=print):
        self.svc = svc
        self.worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}"
        self.fault = fault or os.environ.get("MEDIANIMBUS_FAULT")
        self.log = log

    # -- loop -------------------------------------------------------------------------
    def run(self, *, once: bool = False, poll: float = 0.5, stop: threading.Event | None = None,
            sweep_every_s: float = 30.0) -> int:
        """Process jobs. With ``once`` stop when nothing is due. Returns jobs processed.

        Each pass: recover expired leases, reconcile the outbox, dispatch due intents to
        named executions, then claim one. Retention runs every ``sweep_every_s``.
        """
        from . import retention

        done = 0
        last_sweep = 0.0
        while stop is None or not stop.is_set():
            for a in self.svc.recover():
                self.log(f"[recovery] {a}")
            for a in self.svc.reconcile():
                self.log(f"[reconcile] {a}")
            for a in self.svc.dispatch(fault=self.fault if self.fault == "lost_start_response" else None):
                if a["action"] != "dispatched":
                    self.log(f"[dispatch] {a}")
            if time.monotonic() - last_sweep > sweep_every_s:
                last_sweep = time.monotonic()
                for a in retention.sweep(self.svc)["actions"]:
                    self.log(f"[retention] {a}")
            claim = self.svc.store.claim_next(self.worker_id, self.svc.settings.lease_seconds,
                                              self.svc.settings.max_concurrent)
            if claim is None:
                if once:
                    return done
                time.sleep(poll)
                continue
            self.process(*claim)
            done += 1
        return done

    # -- one attempt --------------------------------------------------------------------
    def process(self, job_id: str, n: int, fence: str) -> str:
        svc, store, blobs = self.svc, self.svc.store, self.svc.blobs
        f = (n, fence)
        hb = _Heartbeat(svc, job_id, n, fence)
        hb.start()
        staging_key = f"staging/{job_id}/a{n}"
        t0 = time.monotonic()
        receipts: dict = {"worker": self.worker_id}

        def stop_requested() -> bool:
            return hb.cancel or hb.lost

        def advance(target: JobState, detail: dict | None = None, **fields) -> None:
            if hb.lost:
                raise FencedOut("lease lost")
            with store.tx() as c:
                job = c.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()
                if job["state"] == S.CANCEL_REQUESTED.value:
                    raise media.Cancelled("cancel requested")
                store.transition(c, job_id, target, actor=f"worker:{self.worker_id}#{n}", fence=f, detail=detail, **fields)
            self.log(f"  [{job_id} a{n}] {target.value}")

        try:
            job = store.get_job(job_id)
            trace_var.set(job["trace_id"] or "")
            advance(S.PROBING)
            ver = store.one("SELECT provider_version FROM upload_versions WHERE upload_id=? AND version_id=?",
                            (job["upload_id"], job["source_version"]))
            src = svc.source_path(job["source_key"], ver["provider_version"] if ver else None, job["source_sha256"])
            if sha256_file(src) != job["source_sha256"]:
                raise UnsupportedMedia("source bytes no longer match the committed sha256", code="source_changed")
            probe = media.probe(src, svc.tools)
            eligibility_notes = check_eligibility(probe, job["source_size"])
            recipe = plan_renditions(probe, job["profile"])
            recipe = replace(recipe, notes=tuple(eligibility_notes) + recipe.notes)
            scratch = plan_scratch(job["source_size"], probe["duration_s"], [r.name for r in recipe.renditions],
                                   recipe.has_audio)
            receipts["scratch"] = check_scratch(scratch, svc.settings.scratch_limit_bytes, svc.settings.blobs)
            est = cost.estimate_job(probe["duration_s"], [r.name for r in recipe.renditions], speech=False, card=svc.card)
            with store.tx() as c:
                store.update_job_fields(c, job_id, f, probe_json=json.dumps(probe), recipe_json=json.dumps(recipe.to_dict()),
                                        recipe_hash=recipe.hash,
                                        estimate_json=json.dumps(est.to_dict() | {"duration_s": probe["duration_s"],
                                                                 "renditions": [r.name for r in recipe.renditions]}))

            advance(S.ENCODING, {"renditions": [r.name for r in recipe.renditions], "recipe_hash": recipe.hash})
            blobs.delete_prefix(staging_key)
            bundle = blobs.path(staging_key)
            bundle.mkdir(parents=True)
            enc0 = time.monotonic()
            for i, r in enumerate(recipe.renditions):
                media.encode_rendition(src, bundle / r.name, recipe, i, svc.tools, stop_requested)
            media.make_poster(src, bundle / "poster.jpg", probe["duration_s"], svc.tools)
            media.build_master(bundle, recipe, svc.tools)
            receipts["encode_seconds"] = round(time.monotonic() - enc0, 3)

            advance(S.VALIDATING)
            receipts["validation"] = media.validate_bundle(bundle, recipe, svc.tools)
            enrich_warnings: list[str] = []
            if svc.settings.quality_checks:
                q0 = time.monotonic()
                q = quality.check_parity(bundle, recipe, src, svc.tools, min_ssim=svc.settings.min_ssim,
                                         warn_ssim=svc.settings.warn_ssim, max_av_skew_ms=svc.settings.max_av_skew_ms)
                q["seconds"] = round(time.monotonic() - q0, 3)
                receipts["quality"] = q
                enrich_warnings += q["warnings"]

            opts = json.loads(job["options_json"] or "{}")
            if opts.get("speech", True) and recipe.has_audio:
                engine = speech.choose_engine(opts.get("script"))
                if engine is None:
                    enrich_warnings.append("captions skipped: no speech engine installed and no script supplied")
                else:
                    advance(S.ENRICHING, {"engine": engine})
                    try:
                        receipts["speech"] = self._captions(job_id, src, probe["duration_s"], engine, opts.get("script"))
                    except speech.SpeechUnavailable as e:
                        enrich_warnings.append(f"captions skipped: {e}")
                    except Exception as e:  # optional enrichment never blocks a valid video
                        enrich_warnings.append(f"captions failed: {type(e).__name__}")
            elif not recipe.has_audio:
                receipts["speech"] = "skipped: silent source"

            advance(S.PUBLISHING)
            files = {}
            for p in sorted(bundle.rglob("*")):
                if p.is_file():
                    files[p.relative_to(bundle).as_posix()] = {"sha256": sha256_file(p), "bytes": p.stat().st_size}
            manifest = {
                "job_id": job_id, "attempt": n, "source_sha256": job["source_sha256"], "recipe_hash": recipe.hash,
                "files": files,
            }
            canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
            manifest_hex = hashlib.sha256(canonical.encode()).hexdigest()
            (bundle / "bundle.json").write_text(json.dumps(manifest, indent=2, sort_keys=True))
            files["bundle.json"] = {"sha256": sha256_file(bundle / "bundle.json"), "bytes": (bundle / "bundle.json").stat().st_size}

            if self.fault == "crash_before_publish":
                self.log(f"  [{job_id} a{n}] FAULT INJECTED: worker process killed before publication")
                os._exit(137)

            pub_key = f"published/{job_id}/{manifest_hex}"
            target = blobs.path(pub_key)
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                shutil.rmtree(bundle)
            else:
                os.replace(bundle, target)
            measured = cost.measured_compute(time.monotonic() - t0)
            with store.tx() as c:
                cur = store.check_fence(c, job_id, n, fence)  # compare-and-swap on the attempt fence
                if cur["state"] != S.PUBLISHING.value:
                    raise Conflict(f"job moved to {cur['state']} before publication")
                c.execute(
                    "INSERT OR REPLACE INTO artifacts(job_id, manifest_hash, bundle_key, files_json, attempt, recipe_hash, created_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (job_id, f"sha256:{manifest_hex}", pub_key, json.dumps(files), n, recipe.hash, time.time()),
                )
                c.execute(
                    "INSERT OR REPLACE INTO published(job_id, manifest_hash, attempt, published_at) VALUES(?,?,?,?)",
                    (job_id, f"sha256:{manifest_hex}", n, time.time()),
                )
                for w in enrich_warnings:
                    store.add_warning(c, job_id, w)
                ws = json.loads(c.execute("SELECT warnings_json FROM jobs WHERE id=?", (job_id,)).fetchone()[0])
                final = S.READY_WITH_WARNINGS if ws else S.READY
                store.transition(c, job_id, final, actor=f"worker:{self.worker_id}#{n}", fence=f,
                                 detail={"manifest_hash": f"sha256:{manifest_hex}", "files": len(files)})
                receipts["manifest_hash"] = f"sha256:{manifest_hex}"
                receipts["measured_usd"] = str(measured)
                store.finish_attempt(c, job_id, n, "SUCCEEDED", receipts)
                svc.settle(c, job_id, measured)
            svc.metrics.inc("jobs_finished_total", state=final.value)
            svc.metrics.observe("job_wall_seconds", time.monotonic() - t0)
            self.log(f"  [{job_id} a{n}] {final.value} manifest sha256:{manifest_hex[:16]}…")
            return final.value

        except media.Cancelled:
            with store.tx() as c:
                try:
                    store.transition(c, job_id, S.CANCELED, actor=f"worker:{self.worker_id}#{n}", fence=f,
                                     detail={"stopped_in_attempt": n})
                    store.finish_attempt(c, job_id, n, "CANCELED", receipts)
                    svc.settle(c, job_id, cost.measured_compute(time.monotonic() - t0))
                except FencedOut:
                    pass  # recovery will settle it
            blobs.delete_prefix(staging_key)
            self.log(f"  [{job_id} a{n}] CANCELED")
            return S.CANCELED.value
        except FencedOut as e:
            blobs.delete_prefix(staging_key)
            self.log(f"  [{job_id} a{n}] fenced out, discarding work: {e}")
            return "FENCED"
        except Exception as e:
            code = e.code if isinstance(e, MediaNimbusError) else "internal_error"
            detail = str(e)[:500] if isinstance(e, MediaNimbusError) else f"{type(e).__name__}"
            with store.tx() as c:
                try:
                    store.transition(c, job_id, S.FAILED, actor=f"worker:{self.worker_id}#{n}", fence=f,
                                     detail={"error": code}, error_code=code, error_detail=detail)
                    store.finish_attempt(c, job_id, n, "FAILED", receipts | {"error": code})
                    svc.settle(c, job_id, cost.measured_compute(time.monotonic() - t0))
                except (FencedOut, Conflict):
                    pass
            blobs.delete_prefix(staging_key)
            svc.metrics.inc("jobs_finished_total", state=S.FAILED.value)
            self.log(f"  [{job_id} a{n}] FAILED {code}: {detail[:160]}")
            return S.FAILED.value
        finally:
            hb.stop_event.set()
            trace_var.set("")

    def _captions(self, job_id: str, src: Path, duration: float, engine: str, script: str | None) -> dict:
        t0 = time.monotonic()
        if engine == "align":
            intervals = speech.speech_intervals(src, duration, ffmpeg=self.svc.tools.ffmpeg)
            words, notes = speech.align_script(script or "", intervals)
        else:
            words = cap.words_from_segments(speech.transcribe(src))
            notes = []
        cues, seg_notes = cap.segment_words(words, duration)
        if not cues:
            raise speech.SpeechUnavailable("no speech found to caption")
        out = self.svc._write_captions(job_id, cues, engine, None, actor=f"worker:{self.worker_id}",
                                       review_status="machine_generated")
        return {"engine": engine, "cues": len(cues), "words": len(words), "notes": notes + seg_notes,
                "revision": out["revision"], "content_hash": out["content_hash"],
                "seconds": round(time.monotonic() - t0, 3)}
