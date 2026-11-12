# Experimental speed tracker — implementation and verification

> Published historical summary of the recorded 12 November 2026 implementation
> run. Runtime health, test counts and temporary review endpoints below describe
> that run, not a continuing monitor or a new-host installation check. Raw local
> diagnostics, recordings, annotated frames and embedded-image HTML are not
> distributed in this repository. The authored progress report and source
> checkout guide are available under `docs/reports` and `docs/SOURCE_CHECKOUT.md`.

12 November 2026. **Software demonstration passed; physical speed accuracy and
field acceptance remain unverified.** CPU-only. USB camera never started by this
task and remains stopped. The normal dashboard is available at
http://127.0.0.1:5173/ with healthy API, PostgreSQL and secure MediaMTX relay.

## Delivered

- Real worker integration: rational source PTS, source epochs, currently observed
  confirmed motor tracks, finite interior gate crossings, section-average km/h.
  Missing observations, invalid clocks, gaps, label changes and source resets
  invalidate incomplete measurements. No calibration is enabled by default.
- Evidence includes both crossing brackets, rational crossing times, pinned
  calibration/configuration hashes, timing bounds, stable traversal identity and
  payload digest. Every result is test-only and field acceptance is false.
- The existing SQLite outbox journals speed evidence in the same frame event as
  tracks. PostgreSQL stores it in `speed_measurements` in that frame transaction.
  Exact retries do not add samples; changed evidence raises an explicit conflict
  and retains the journal for review. SQL triggers reject history updates/deletes.
- API camera/session/calculation/direction scope, empty-population nulls,
  arithmetic mean and linear P85. More than 10,000 samples is explicitly rejected.
  Summary polls fetch scalar speeds rather than full JSON evidence.
- Main React panel shows per-track speed/quality, TEST ONLY calibration warning,
  saved sample count, mean and P85. Statistics pool both directions explicitly,
  poll every five seconds, use a five-second HTTP deadline, and clear on stop,
  source-scope changes or request failure. Scope changes abort pending requests.
- Documentation: `docs/LIVE_SPEED.md`; explicit disabled-by-default setting
  `ANALYSIS_SPEED_CALIBRATION`; CLI `--speed-calibration`/`--speed-camera-id`.
  No packages, model weights, paid services, GPU runtimes or accounts were added.

## Actual supplied-video demonstration

Source: https://www.youtube.com/shorts/goeU8KsBkcE, using the existing local cached
file. SHA-256 `ebb6cdca33028ab1199ea3d9a3ef2c334fceaddf0f936d021f6bb17a239c22ee`.
720×1280, 285 frames, about 23.976 source FPS. Source dates are explicitly simulated.

Final frozen run: `video-release/result.json` and `observations.jsonl`.

| Check | Verified result |
|---|---|
| Frames emitted and accepted | 285 / 285 |
| Saved observed track records | 19; this is not a ground-truth vehicle count |
| Completed speed traversals | 3 |
| Evidence matches PostgreSQL | Exact record match |
| Additional samples after exact frame retry | 0 |
| Final received processing rate | 22.25 FPS in this short file replay |
| Engine/adapter speed stage | Median 0.3201 ms, P95 0.5284 ms |
| Final writer queue | Empty |

The selected gates use an **invented 10 m distance** solely to test the calculation.
Their sample mean is **38.88 TEST km/h**, P85 **41.64 TEST km/h**. These are not
verified physical speeds. Three eligible complete traversals are not an assertion
that only three vehicles appeared or that all vehicles obtained speed estimates.

`ui-review` ran the same real CPU/PG pipeline intentionally at 5 FPS. Main React
was directly verified through browser controls: frame138 displayed track:5 at
43.4 TEST km/h, then N=3/mean38.9/P8541.6; stopping removed all current values.
The three crossing pairs and speed values match the final 22.25 FPS run to
1e-12 relative tolerance. This verifies independence from processing rate, not
physical speed accuracy. See `ui-verification.md` and
`preservation-and-clock-verification.json`.

Earlier runs achieved 26.24–26.48 FPS. Background load and startup effects varied;
the final run overlapped backend checks. The source itself is about 24 FPS. These
short replays do not establish a sustained live USB frame-rate guarantee. The
speed-stage timing excludes gate drawing, API validation and database work.

## Final checks and review

| Suite | Passed | Failures / skips |
|---|---:|---:|
| Backend affected regression/integration matrix | 168 | 0 / 0 |
| Vision/timing/worker/async/study integration | 64 | 0 / 0 |
| Pure speed engine | 29 | 0 / 0 |
| Frontend API/presentation/regression tests | 48 | 0 / 0 |

Frontend TypeScript/Vite production build passed. Its existing large-bundle
warning remains; no packaging optimisation was part of this feature. Final
independent QA passed 44 artifact/HTTP checks. Reviewer closed all identified
findings. All 18 specialist roles contributed bounded reports in `roles/`.
The final 23-file source freeze was checked against the actual process timeline.

Coverage includes endpoint/tangent touches, incomplete and return traversals,
variable/large rational PTS, missing clocks, epochs/resets, track absence,
confirmation/label changes, timing brackets, capacity, malformed metadata,
camera mismatch, immutable conflicts before replay fences, outage/restart,
PG-commit-before-SQLite-acknowledgement, additive migration preservation,
SQL immutability, summary scoping/empty sets/10,000 boundary, timeout and abort.
No finite suite proves every possible real traffic or camera condition.

Initial real replay failures and independent findings are retained in earlier
run folders and role reports. They led to timing-field allowlist, canonical-clock,
validation, immutable replay, finite endpoint, UI status, HTTP deadline and
diagnostic result snapshot corrections. Only the final named evidence is used
for the completion claim.

## Preserved state and operational limits

All original public study table rows match their pre-task hashes; model weights,
environment, lockfiles and relay configuration match protected-file hashes.
Only the additive speed table/guards and Alembic revision changed. The normal
speed table has zero rows: diagnostic measurements used private schemas, which
were removed only after writers and workers stopped. Durable JSON/HTML/JPEG
evidence remains. No Windows security settings were changed.

Normal API was restarted with the final route loaded; its OpenAPI includes
`summary_only`. Camera and analysis are requested off, CPU configured, pending
writes zero, relay healthy. Temporary file-demo APIs and the private Vite server
were closed. Normal API/dashboard/relay services remain available.

Use `review.html` for a self-contained retained review; it needs no running test
API. See `source-freeze.json`, `backend-test-result.json`, `vision-test-result.json`,
`frontend-tests.log`, `performance.json`, `normal-status-final.json`, and both
final replay cleanup reports for supporting evidence.

Before real survey use: provide independently measured road-path distances,
verify a fixed calibrated viewpoint/contact geometry and source time, obtain
independent speed ground truth and agreed error/coverage criteria, then validate
representative conditions. Image-linear interpolation and bounding-box ground
contact are approximations. Different turning paths need suitable separate
calibrations. Physical identity splits, camera movement and occlusion remain
material risks. Approved survey exports, field acceptance and 72-hour acceptance
are not unlocked by this experimental feature.
