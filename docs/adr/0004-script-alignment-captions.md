# ADR 0004: Script alignment as the default caption path

**Status:** accepted (2026-12-18)

## Context
The plan's speech adapter is Amazon Transcribe. Locally, speech recognition needs a model download, and the
portfolio build must run offline in CI.

## Decision
When the owner supplies the script, captions are built by aligning its sentences to speech regions found with
FFmpeg's `silencedetect`. No model is needed. faster-whisper is an optional extra for clips without a script. All
machine captions start as `machine_generated` and summaries say so until an owner reviews a revision.

## Consequences
- Captions work offline and are testable against synthetic speech with a known timeline (median start error 0.23 s
  in E05).
- Alignment depends on pauses between sentences; an unusual pause can shift a cue, which is why review stays part of
  the flow.
- WER on human speech is not measured here.
