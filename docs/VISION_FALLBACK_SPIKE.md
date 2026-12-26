# Vision OCR Fallback Spike (Issue #62)

Status: design spike on branch `t3/sck-ocr-fallback-spike`, not wired into runtime or CLI. All
Python behavior below was exercised with synthetic frames and OCR boxes unless stated otherwise.

## Goal

The macOS accessibility tree exposes only the window shell, not message text ("零取钥感知").
ScreenCaptureKit captures the window while backgrounded or occluded; a minimized window returns
a tiny thumbnail and must be rejected. Vision OCR reads the visible message pane. The database
stays primary; capture supplies only real-time and incremental gaps.

## Architecture

The deterministic state machine lives in `src/chatvault_mcp/vision/`. Each tick is
`poll -> lock -> capture -> gate -> frame diff -> crop -> OCR -> aggregate -> suffix diff ->
reconcile -> save`. Adapters, clock, and paths are injected for testability.

- [`capture.py`](../src/chatvault_mcp/vision/capture.py): `Frame`, `FrameGate`, `CHAT_VIEWPORT`
  (`left=0.34, right=0.932, top=0.08, bottom=0.77`), `viewport_rect`, `crop_viewport`,
  `FrameChangeDetector`, `CaptureLock`, `SubprocessCaptureAdapter`. The gate rejects empty
  frames, windows below `200 x 240 pt` (a minimized thumbnail is about `46 x 92 pt`), and
  `black_ratio >= 0.98`. Unchanged frame hashes skip OCR. The lock is a non-blocking `flock` plus
  an in-process set. Cropping recomputes pixel hash and black ratio.
- [`ocr.py`](../src/chatvault_mcp/vision/ocr.py): `Box`, `OCRBox`, `OCRResult`, `Bubble`,
  `classify_side`, `aggregate_bubbles`, `diff_bubbles`, `normalize_text`, `text_hash`,
  `SubprocessOCREngine`. Side prefers `side_hint`, then bubble color (green: `g >= 80` and
  `g - max(r, b) >= 18` is self/right; otherwise peer/left), then geometry (`center >= 0.5`).
  Aggregation groups same-side boxes into rows, joins same-row boxes with spaces, stacks rows
  while the vertical gap is within `0.6 * line height`, joins lines with `\n`, and uses minimum
  box confidence. Suffix diff matches previous bubble-key tail to current prefix and emits only
  appended bubbles; no overlap flags a resync for reconciliation.
- [`reconcile.py`](../src/chatvault_mcp/vision/reconcile.py): `DBMessage`, `BubbleEvent`,
  `OCRAnnotation`, `ReconciledMessage`, `ReconcileResult`, `ReconcileState`, `reconcile`.
  Matches by sender (`left -> peer`, `right -> self`), canonical text hash (NFKC, zero-width
  removal, whitespace fold, casefold), and `+/- 300 s`, closest timestamp first. DB wins: a
  match annotates the DB row (source, confidence, bbox, `ocr_confirmed`); an unmatched event
  becomes `vision_fallback`; later DB catch-up drops the fallback and the DB row is the single
  entry. Duplicate DB ids are deduped. Same-tick identical events become distinct fallbacks;
  later repeats match seen hashes and are suppressed. Low confidence (`< 0.75`) is reported only
  when it is a new change; otherwise it increments `suppressed_low_confidence`. State stores
  sender, hash, timestamp, confidence, bbox, last bubble keys, and last frame hash, never message
  text, contacts, or account ids.
- [`pipeline.py`](../src/chatvault_mcp/vision/pipeline.py): `VisionFallbackPipeline`,
  `PipelineResult`. Rejected or unchanged frames return before OCR; OCR errors restore the prior
  frame fingerprint for retry. State persists to a `0600` file and restores dedup plus the
  frame/bubble baseline on restart.

The Swift helper is [`tools/sck_ocr_probe.swift`](../tools/sck_ocr_probe.swift). It uses
`SCScreenshotManager.captureImage` with `SCContentFilter(desktopIndependentWindow:)`; `--watch`
builds the filter and configuration once and reuses them. It crops the viewport before
`VNRecognizeTextRequest` (`accurate`, `zh-Hans`, `en-US`), samples box background for side,
computes an RGBA SHA-256 and black ratio, and emits JSON. Modes: `--check-permission`,
`--list-windows`, `--capture-frame`, `--ocr`, `--watch`. Build:

```sh
swiftc -parse-as-library -O tools/sck_ocr_probe.swift -o /tmp/sck-ocr-probe
```

The helper never activates or raises a window and never prints titles. OCR text is redacted
(`[redacted:<length>]`) unless `--show-text` is explicit.

## Permissions

Screen Recording permission is required for SCK and must be granted to the terminal or host app
launching the helper. `CGPreflightScreenCaptureAccess()` checks without prompting; only
`--request-permission` calls `CGRequestScreenCaptureAccess()`. No Accessibility permission is
needed because the AX tree is not read.

## Privacy

- Frames stay in memory. The helper emits metadata and boxes; no pixels are written to disk.
- The viewport crop excludes title bar, session list, avatars, and composer. Window titles are
  never read or printed.
- Logs and persisted state contain no message text, contact names, or account identifiers; state
  stores hashes and geometry only. Tests use synthetic strings.
- `SubprocessOCREngine` defaults to `show_text=False` (redacted). Integration must opt in
  explicitly after review.
- Lock and state files use `0600` via existing private-file helpers.

## Limitations

- Viewport text recall was about 91%; OCR punctuation and line breaks can differ. Canonical
  hashing folds whitespace and case but cannot eliminate mismatches.
- OCR has no trusted timestamp; reconcile uses capture time within `+/- 5 minutes`, so identical
  messages far apart or delayed captures can mis-associate.
- Only text bubbles in the viewport are covered; images, voice, cards, quotes, and system notices
  are out of scope. Window selection heuristically picks the largest window of the bundle.
- Viewport constants and grey/green colors assume the measured light theme and layout.
- `--watch` caches the filter in one process, but Python adapters call the helper per step and
  pay setup again. A minimized window is rejected by the gate; a hidden window may return a blank
  frame and OCR returns nothing, preserving the baseline.

## What was actually run

- Automated: `tests/test_vision_fallback.py` has 16 synthetic tests covering minimized and
  black-screen gates, unchanged-frame OCR skip, viewport crop, color/geometry grouping,
  multiline/same-row aggregation, suffix diff, DB dedup and sender/window matching,
  low-confidence suppression, DB catch-up replacing fallback, restart persistence without plain
  text, corrupt state, single-instance lock, OCR failure rollback, and helper JSON/error paths.
  All 16 passed with the repository virtualenv.
- Live probe: compiled the helper with `swiftc` cleanly. `--check-permission` returned
  `{"screen_recording":true}` without prompting. `--list-windows` plus `--capture-frame`/`--ocr`
  (redacted) ran against one non-activated window returned by the helper: capture reported
  464 x 347 pt at 2x, OCR returned zero boxes, and no real text, titles, or contacts were printed.
  No prompt, activation, or `--show-text` inspection occurred.
- Not verified live: chat-pane OCR accuracy, real DB reconciliation, watch timing, and runtime
  integration. Python subprocess adapters are covered only by unit and missing-helper tests.

## Future integration points

- Call `VisionFallbackPipeline.poll(db_messages)` every 2-3 seconds from the macOS watcher only
  when key access is unavailable. Feed DB rows, consume `ReconcileResult.new_fallback` and
  `ocr_annotations`, and persist fallbacks through the normal store.
- Store lock and state under the private app data directory; keep `show_text=False` until logging
  and state are reviewed.
- Later, replace per-step subprocess adapters with a long-lived helper consuming `--watch` NDJSON
  to reuse the cached `SCContentFilter`, and add a runtime gate plus docs outside this spike.
