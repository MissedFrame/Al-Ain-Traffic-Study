# CPU-only 20 FPS implementation — 2026-11-09

**Outcome:** YOLOv8n and faster annotated-image polling are implemented and independently checked. The selected 30 FPS worker ceiling delivered **756 unique decoded analysed images in 30 seconds: 25.2 FPS**, with **at least 21 in every complete overlapping one-second window** of that offline run. Relevant checks pass: **170 tests + frontend build**. **Live-camera performance is unperformed; the camera stays stopped.**

## Selected behavior and preserved contract

Dare explicitly chose the faster model after comparing medium/small/nano CPU results. Existing YOLOv8n replaces the medium default without another model-choice approval. The checked selection is OpenVINO CPU, FP32, input 640, six performance-core inference threads, one stream, confidence 0.25, NMS 0.45, six generic road-user classes, ordered motion tracking and pipelined JPEG output. LV/MV/HV classification remains disabled. The final processing ceiling is **30 FPS**, leaving delivery headroom for the 20 FPS target; achieved browser throughput is measured separately.

Active metadata is `models/active-model.json`. Actual nano ONNX SHA-256 is `2978db707f219624d58e58e72d9819d6fd205da7807d9959a852beaedbe95009`. Effective settings and real worker runtime were checked. Root scoped local environment edits to analysis weight/FPS; evidence includes safe allowlisted analysis runtime fields and hashes, never serialized raw environment/credentials. QA verified typed effective settings, not every unseen environment entry. Prior selection and rollback values are preserved in `active-model-before.json` and `config-rollback.json`.

`frontend/src/analysisPolling.ts` replaces the prior 80 ms browser floor with serial output-rate oversampling at 1.6×, bounded to 25–500 ms. Two unchanged replies are allowed before stall backoff; unknown rate retains the 200 ms default. Session/frame cursors, stale guards, abort cleanup and unique successful image-load accounting remain in place.

A necessary local PostgreSQL startup correction places its open server log in `data/logs/postgres.log`, outside PGDATA. Root reproduced a recovery sharing-lock failure, then gracefully restarted the existing cluster. The startup script subsequently reported already running when invoked again. QA verified reachability and inspected the source; it did not independently reproduce interrupted-stop recovery.

## Actual browser demonstration

The real path is fixed local clip → actual nano CPU inference → ordered tracker/annotation → bounded JPEG/JSON publication → actual `AnalysisSupervisor` → isolated contract-compatible FastAPI latest endpoint → actual `AnalysisPanel` loads/explicit decodes/animation callbacks. Production `create_app` routes/lifespan are not mounted; separate API tests exercise them.

The loopback-only harness imports no camera component or production database/persistence app. A fail-closed process factory substitutes one fixed local file for the expected worker source. The page prominently states offline fixture, camera STOPPED and saving disabled.

| Decoded-browser measurement | First cap 25, retained | Selected cap 30 |
| --- | ---: | ---: |
| Duration after 50 loaded-image warmup | 30 s | 30 s |
| Unique decoded images | 718 | **756** |
| Average decoded updates/s | 23.933 | **25.2** |
| Complete fixed one-second bins | 20–26 | **23–28** |
| Minimum complete overlapping one-second count | 19 | **21** |
| Consecutive-gap p95 / maximum | 56.6 / 140.3 ms | **55.8 / 104.0 ms** |
| Source-frame ID range; skips within range | 51–771; 3 | 54–812; 3 |

Both runs use the same existing continuous 1280×720, 25 FPS, 1,500-frame local traffic clip and model bytes, with no cycling. Root, QA and Data Analyst independently reconcile unique browser identities against actual supervisor receipts. The final run has the same 756 unique identities in load, decode and animation-callback streams, with no unmatched receipt. The selected runtime reports nano/OpenVINO CPU/FP32/640/six P-core threads/motion tracker, classifier disabled and zero restarts.

Data Analyst exhaustively checks half-open windows `[s,s+1000)` at event boundaries and between boundaries. For the selected run, measurement is `[8212,38212)` ms and complete-window starts span `[8212,37212]`; all three streams have minimum 21. The old cap-25 failure is preserved. These sequential observations do not isolate the cap's causal effect or establish an unbounded guarantee. A 104 ms maximum gap also means perfect 50 ms spacing is not established.

Artifacts under `output/vision/fps20-2026-11-09/`:

- `browser-demo-cap30.json`, `sliding-windows-cap30.json`: final event-level evidence and rolling-window result.
- `browser-running-cap30.png`: visibly annotated traffic during the final run; PM/QA/Reviewer inspect the saved visual.
- `browser-demo.json`, `sliding-windows.json`, `verified-summary.json`: preserved first-run evidence.
- `browser-result.png`: first-run statistics after stop/preview clear. `browser-running.png` is a separate short visual run, not a frame from the first measured session.
- `demo_server.py`, `demo_server_cap30.py`, `demo.tsx`, `build-demo.mjs`: reproducible isolated harness. Normalized server copies differ only in cap and evidence filename.

Load/decode callbacks and animation opportunities do not prove physical monitor presentation. File-processing capacity is not fresh live-camera observations or sensor-to-screen freshness. No USB/RTSP source was opened. This is a bounded offline software-throughput result.

## Passing tests and real persistence check

Independent QA executed **5 frontend + 95 backend + 70 vision = 170 passing tests**. Successful backend/vision runs have zero skips. TypeScript and Vite build pass with the existing bundle-size warning. Exact commands, logs, snapshots and coverage are in `qa/REPORT.md`.

The first vision discovery used `vision-training` and retained three import errors because OTVision was absent there. The documented existing `vision-openvino` environment passed all 70 tests without installing anything. A read-only database identity assertion was corrected for PostgreSQL's inet text formatting; its diagnostic is also retained.

Separate root and QA real-nano runs each exercise 40 ordered frames through validated IPC, a temporary SQLite outbox and an isolated `test_traffic_*` PostgreSQL schema: seven tracks, 262 observations, correct counts/watermark/session closure, zero pending/dropped writes. This uses a bundled finite fixture, not the browser workload. `persistence/offline-pipeline.json` records root's run; `qa/persistence/offline-pipeline.json` retains the independent rerun.

Fresh post-exit QA checks verify all 20 public tables' content/count fingerprints unchanged: 126 tracks, nine sessions, revision `b5c9d021a630`; zero test schemas remain. A pre-cleanup report Boolean alone was not accepted as cleanup proof. The functional suites and persistence source remain unchanged between the final cap selection and their successful checks; only targeted final config/hash/performance audits are required.

The browser benchmark disables saving. The separate 40-frame persistence runs use a 25 FPS cap; they do not establish cap-30 storage capacity. Sustained simultaneous browser-plus-PostgreSQL capacity is **not measured**. Supervisor processed counts or volatile enqueue acceptance are not durable commits.

## Acceptance and handoff

| Criterion | Evidence state |
| --- | --- |
| Selected faster nano/default and bounded serial browser polling | Implemented; safe settings/model/README checked |
| Actual annotated offline browser demonstration | Supported by real inference/API/actual component events and running visual |
| At least 20 in every complete overlapping second of the final 30 s | Supported: minimum 21; no unbounded/live guarantee |
| Relevant passing tests | Supported: 170 tests + frontend build |
| Ordered real persistence without public-data contamination | Supported: independent 40-frame run, fingerprints and zero test schemas |
| All 18 requested personal roles participate | Supported; details and phase limits in `team-status.json` |
| Live USB/RTSP 20 FPS | Unperformed; camera remains stopped |
| Representative accuracy or sustained combined browser/storage capacity | Unmeasured |

All 18 canonical personal definitions were discovered and read. Bounded advisory/source passes precede implementation; one owner handles each writable artifact. Root runs inference serially, then explicitly hands CPU to QA. Reviewer independently inspects actual final product/harness/evidence rather than relying on completion claims. Lack of original before-source/diff limits introduced-line attribution. Tests, saved-browser auditing, actual model/DB execution and live operational validation are kept distinct.

Root stopped the owned fixture server after checking its exact command. Final read-only QA verifies ports **8000, 5173 and 18080 are closed**; the local PostgreSQL service remains healthy at loopback 5432. No camera, FFmpeg capture, analysis worker, API or dashboard is left running. No continuing background supervision is implied.

No installs, downloads, GPU work, paid calls, new accounts, deployment, public database test writes or public schema migrations occurred. Backend migration tests ran only in disposable test schemas. No representative new accuracy-equivalence claim is made: nano's known historical recall/classification trade-off against the retained medium checkpoint remains accepted.

## Sources and capability use

Researcher used built-in web for current [React effect cleanup](https://react.dev/reference/react/useEffect#fetching-data-with-effects), [serial polling](https://developer.mozilla.org/en-US/docs/Web/API/Window/setInterval#ensure_that_execution_duration_is_shorter_than_interval_frequency), [image decoding](https://developer.mozilla.org/en-US/docs/Web/API/HTMLImageElement/decode) and [animation callbacks](https://developer.mozilla.org/en-US/docs/Web/API/Window/requestAnimationFrame). This supports cancellation/scheduling and evidence limits, not runtime proof. Firecrawl tools were available but not invoked or connection-tested; no paid call ran. Root used the connected in-app browser for actual local demonstrations. Other app integrations were unnecessary.
