# ScreenCaptureKit and Vision implementation notes for #62

The spike is now available as [a local, opt-in CLI](VISION_FALLBACK.md). The database path remains independent.

## Native capture

[The Swift helper](../tools/sck_ocr_probe.swift) uses a desktop-independent window filter and SCScreenshotManager. Each poll checks the selected window still belongs to WeChat and refreshes visibility and size. It reuses the filter and configuration while the window size is stable. Capture and OCR use the same frame. A crop failure cannot fall back to the whole image. Only the pane is fingerprinted for OCR. Empty recognition retries on the next poll.

In default mode, each text box gets a process-local HMAC token. Equal-length strings can still be distinguished. No reusable content identifier is printed by the CLI. The native helper protocol is internal. The CLI accepts only known statuses and builds a separate versioned JSON response from allowlisted fields.

## Python integration

- [runtime.py](../src/chatvault_mcp/vision/runtime.py) compiles the bundled source on demand, holds a single-process advisory lock across the whole watch and consumes the native stream.
- [ocr.py](../src/chatvault_mcp/vision/ocr.py) groups same-side boxes into rows and combines adjacent rows using their line heights. The previous suffix and current prefix determine the overlap.
- [pipeline.py](../src/chatvault_mcp/vision/pipeline.py) shares frame reconciliation between the native stream and injected test adapters. The CLI never passes a state path.
- [reconcile.py](../src/chatvault_mcp/vision/reconcile.py) supports DB-first matching for callers that already have trusted rows and plaintext observations. Sender, normalized content and a five-minute observation window are heuristics. The CLI only uses the no-database path.

## Verification

```sh
pytest -q tests/test_vision_fallback.py tests/test_vision_cli.py tests/test_sanitization.py
swiftc -parse-as-library -O tools/sck_ocr_probe.swift -o build/sck-ocr-probe
```

Create the build directory first. Python tests use synthetic frames, OCR boxes and private temporary homes. They exercise redaction, error handling, incremental alignment and DB reconciliation without inspecting real accounts. The compiler check alone does not establish permission, capture success or OCR accuracy. Use the [redacted first-run checks](VISION_FALLBACK.md#first-run) to verify a particular Mac and window layout.
