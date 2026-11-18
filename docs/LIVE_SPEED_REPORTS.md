# PostgreSQL speed measurements in study reports

This reporting integration uses experimental section-speed measurements already saved by the CPU vision pipeline. A section speed is the measured distance between two gates divided by the source-video time spent travelling between them. It is not an instantaneous speed at a point.

```mermaid
flowchart LR
  W[CPU video worker] --> J[Durable frame journal]
  J --> P[(PostgreSQL speed_measurements)]
  P --> S[Read-only repeatable-read study snapshot]
  S --> R[Retained measurement rows and grouped statistics]
  R --> PDF[Draft PDF]
  R --> X[Excel workbook]
  R --> C[CSV tables]
```

The journal and database preserve measurement identity and crossing evidence. The study snapshot freezes the selected database rows. All package formats use that retained snapshot so later database arrivals cannot change an existing package.

## Selection and time basis

New snapshot schema4 uses the study's saved cameras and half-open interval to select known speed rows with `start <= observed_at < end`. `observed_at` is the mapped **second chronological interpolated gate crossing**, or section-traversal completion. Confirmation/emission frames, live decode UTC, receipt time and database time are never substitutes. This is the software's explicit convention, not a field method prescribed by the presentation.

An offline worker repeats a positive declared anchor binding the actual first native PTS, rational time base, epoch and aware origin. Timing is derived separately from the unchanged original speed evidence: anchor UTC plus crossing rational seconds minus anchor PTS seconds. Exact total UTC microsecond ticks are rounded nearest/ties-to-even. The same canonical projection is used for query boundaries and frozen-row verification; a submicrosecond instant may quantize onto a boundary. Timing evidence and its hash are independently immutable. Original measurement IDs, speed payload hashes, formula and exact mean/P85 grouping are unchanged.

TEST_ONLY or `recorded` origins remain declarations, not authenticated physical capture UTC. Live decode timestamps provide no anchor. Missing mapping is unknown; malformed/conflicting anchors or timing are rejected. Epoch/time-base changes fence the old anchor. No `created_at` backfill, implicit legacy enrichment or clock fallback is allowed.

Historical schema3 snapshots retain their original `start <= created_at < end` ingestion selection and labels. PostgreSQL `created_at` uses transaction-start `now()`, not an exact commit-time clock. Delaying first ingestion to a later transaction demonstrates the old selection problem; delaying only a commit does not. Historical files/hashes and schema2 speed-not-captured meaning are preserved, not silently reinterpreted.

## Separate unknown-timing diagnostics

Schema4 freezes `speed_timing_diagnostics` separately: selected cameras, all their retained sessions, all-null observation timing, and `diagnostic_start <= created_at < diagnostic_end`. Initially these numeric bounds equal the requested observation bounds, but their names, basis and meaning remain separate in the manifest and editable output. The rows retain full original speed evidence/identity/hash and reason `observation_mapping_not_retained`; projection fields stay null.

This diagnostic N is **not** the number of unknown traversals occurring in the observation period, loss, coverage or an observation denominator. Unknowns outside its ingestion interval are uncounted. Diagnostics enter neither known mean nor P85. Empty known observations, present unknown diagnostics, unavailable evidence and historical speed-not-captured are distinct; null/undefined speed is never replaced by zero.

Speed populations remain separate by camera, analysis session, calculation hash and direction. The calculation hash binds the gate configuration and distance calculation. This prevents a headline mean or percentile from silently combining different cameras, calibrations or directions. A site label alone does not establish a validated site-wide speed population.

## Meaning of results

Each populated group reports its sample count, arithmetic mean and 85th percentile in km/h. The percentile uses linear interpolation at position `(n - 1) * 0.85` in the ordered values. An absent population has unknown/null speed, not zero km/h. A completed traversal is a sample; a track or a detection is not automatically a speed sample.

Stored measurements retain `test_only=true` and `field_accepted=false`. Successful persistence, export and arithmetic tests do not establish physical distance accuracy, camera geometry accuracy, identity accuracy or field acceptance. The supplied traffic-video demonstration uses a synthetic ten-metre distance and cannot validate real road speeds.

Legacy offline `speed_samples` remain a separate exploratory source. They are not merged with PostgreSQL measurements or substituted when PostgreSQL data is unavailable.

## Using the exports

In the study workbench, save the selected cameras and start/end interval, evaluate the saved draft, and generate a study package. New schema4 speed selection uses mapped completion observation time; retained schema3 exports keep ingestion selection. Passage and turning selections and weekday comparison semantics remain unchanged.

The package adds four editable tables:

- `raw_speed_measurements`: measurement IDs, projected values and complete crossing/calibration evidence.
- `speed_summary`: sample count, mean and P85 for each separate population.
- `speed_status`: captured, empty, unavailable or historical-uncaptured state, counts and limitations.
- `speed_timing_diagnostics` (schema4 only): separately bounded unknown rows with original evidence/created_at, null timing and explicit reasons.

Each new speed export carries both named observation and diagnostic intervals, time basis/convention/precision and snapshot/input bindings. Raw known rows expose canonical six-fraction UTC `observed_at`, independent `created_at`, timing JSON and timing hash. Large tables can span numbered CSV parts and workbook sheets; the package manifest lists every part. `speed_outputs` gains the diagnostic pointer only for4; `speed_timing` freezes versioned timing/status/universe metadata. Existing `six_outputs` and legacy `speed_inputs` / `speed_results` retain their established meanings. The PDF separates observation-selected statistics, unknown diagnostics and legacy speed samples.

New captures explicitly request snapshot schema4 with mandatory known, diagnostic and known-summary tables, including empty tables. Default legacy writer inference and retained schema2/3 readers remain compatible. Historical version2 reports speeds **not captured**; schema3 remains ingestion-selected. Re-export uses retained rows only, recomputes timing/raw/group statistics and never recaptures later arrivals.

## Migration / rollout status

The additive migration after `f810ab3d9624` adds nullable observation timestamp/timing JSON/hash and consistency/index support. Existing rows remain all-null; there is no original-data backfill or immutable-trigger weakening. Migration `0a9c72de4b61_speed_observation_time.py` is prepared for separately authorized private-database testing. **It has not been applied to the original database by this implementation.** Original rollout is a separate authorized dependency. Missing upgraded schema must fail visibly; it must not fall back to ingestion selection.

## Operational boundaries

The reporting path reads database rows directly inside the study snapshot transaction. It does not fetch them through the live diagnostic endpoint, whose 10,000-row cap is intended for diagnostics. Complete exports use the existing streamed CSV and Excel sharding workflow and explicit storage/cell/manifest bounds. A technical bound must fail visibly rather than publish a truncated population.

Temporary SQLite files sort retained speed values and compute exact per-population statistics with bounded application memory. PostgreSQL remains the durable live store. Re-export recomputes statistics from the retained raw evidence and checks them against the retained summary, so it can detect disagreement without querying a changing live database. Percentiles use the complete population rather than a sample or approximation.

Generating reports does not start capture, activate a speed calibration or change CPU/GPU configuration. The USB camera remains controlled by the explicit Start/Stop workflow.

## Verification

Historical schema3 implementation and runtime verification results from 2026-11-12 are recorded in the task's retained local evidence under `output/implementation/speed-reports-2026-11-12/`. These local outputs are excluded from source publication and do not verify the schema4 timing changes. Acceptance requires real PostgreSQL scope/boundary tests, retained-snapshot integrity checks, complete exports above 10,000 measurements, cross-format reconciliation and an actual CPU file replay through persistence and report generation.

That historical schema3 replay processed all 285 frames of the supplied Short on OpenVINO CPU and saved three completed test traversals. The study HTTP evaluation/package/download path passed; measurement IDs, payload hashes, values and grouped statistics matched PostgreSQL, retained snapshot, CSV and Excel. The six-page generated PDF was rendered and inspected, and its group identifiers/mean/P85 matched the same population. These are historical local software checks using synthetic distance, not accepted survey results or current schema4 timing proof. Current regression and independent-review evidence belongs in the task's completion record.
