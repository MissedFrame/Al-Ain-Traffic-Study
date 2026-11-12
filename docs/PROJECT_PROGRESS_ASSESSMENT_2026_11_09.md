# Project progress assessment — 2026-11-09

**Estimated software capability toward the PowerPoint outputs: about 20% (judgment range 15–25%). Accepted complete study outputs: 0 of 6 evidenced.** These measure different things. The percentage credits supporting implementation; it is not contractual completion, field progress, elapsed effort, accuracy or a delivery-date forecast. Independent Data Analyst arithmetic, QA evidence challenge and Reviewer consistency checks are complete.

The application has a substantial live observation, tracking, provenance and durable PostgreSQL foundation. Recent classifier work also built tooling and assessment storage. That work does not equal the six study outputs in the deck: calculation, calibrated measurement, classification release, diagrams and exports remain unfinished.

## Source and scoring

The original 13-slide Traffic_data_collection_study_al_ain.pptx has SHA-256 b854e9cb4f607f9ebb076ad94d73f6783bd61daf0a25f7eb07a43f35bb511c2e. Root verified it unchanged. Assessment uses extracted text, tables and notes, not a claimed visual rendering. Six named slide-12 deliverables form the denominator; repeated objectives/examples across other slides are deduplicated. Source extraction and verification are in output/vision/requirements-assessment-2026-11-09.

Each deliverable has equal weight because the deck supplies no effort/cost/priority weights. Credit anchors: 0 absent; .25 supporting scaffold/tooling or metadata access, with no usable target output; .50 usable partial feature; .75 integrated output awaiting study validation; 1 complete output supported by validation/acceptance evidence. This is an explicit judgment rubric, not a measured engineering-work percentage.

| Deck deliverable | Slides | Current evidence and missing behavior | Credit |
|---|---|---|---:|
| D1: 15-minute/hourly/daily volume tables | 3, 6, 12 | Track persistence and interval schema exist. No validated passage-count producer, aggregation or interval output. Saved track rows are not traffic volumes. | .25 |
| D2: AM/PM/site-peak turning diagrams, LT/through/RT by approach | 3, 8, 9, 12 | Movement/event structures exist. No movement attribution, peak selection or diagram generation. | .25 |
| D3: LV/MV/HV/MC summaries | 3, 7, 12 | Classification tooling and durable assessment history implemented. Current classifier disabled; no approved v2-compatible bundle, representative pilot or summary producer. Generic labels do not establish the study taxonomy. | .25 |
| D4: Average and 85th-percentile speed results | 3, 10, 12 | Calibration/speed/statistic fields exist. No calibrated speed producer, usable trajectory measurement or validated output. | .25 |
| D5: Final traffic-study PDF | 2, 12 | No study PDF/report-generation workflow or completed engineering study found. Software documentation is not the requested report. | 0 |
| D6: Editable raw and processed Excel/CSV | 12 | Actual per-track read API provides metadata access. No required exporter or study dataset. The deck leaves raw dataset contents undefined; a full trajectory archive is not an explicit deliverable. Credit API access separately from shared schema. | .25 |

Calculation: (.25+.25+.25+.25+0+.25)/6 × 100 = **20.83%, rounded to about 20%**. Strictly giving D6 no credit because the required file formats are absent yields 16.67%; an alternative policy awarding .50 for D3’s supporting tooling yields 25%. That optimistic policy does not meet the base rubric’s usable-partial-feature anchor. Rounded 15–25% describes these two selected scenarios, not a comprehensive uncertainty bound or statistical confidence interval. One quarter-point change moves the index by 4.17 percentage points, so decimal precision would mislead. Shared foundations make the credits dependent; this sum is not independent completed effort. No deliverable earns accepted-output credit.

## Separate field and validation blockers

Slides 4–5/13 require approved vantage points, calibration/time synchronization, at least 72 hours continuous recording per location, representative weekday/weekend coverage and avoidance of abnormal conditions. The short local experiment and recording-disabled live path do not satisfy this. The current camera-stop instruction governs the assessment; it does not cancel the future recording obligation. No field-completion percentage is invented.

Slides 5/13 require quality/completeness validation. Fresh source evidence shows the three pilot JSONL manifest, permission and split files empty, while taxonomy and dataset-structure files are nonempty. The fresh classifier-folder check found only README. Retained P6 readiness evidence lists nine real-data gates blocked for missing evidence/readiness; it was not rerun in this assessment, and these are not nine failed field trials. Prior software tests prove contracts and persistence, not representative traffic accuracy or completed study outputs. The latest metadata replay fixes the main ID split but still produces two confirmed tracks for the known single-person episode; track totals cannot be treated as unique vehicle counts.

Existing motion_v1 LV/MV/HV study bundles are blocked under the current motion_v2 tracker until compatibility is updated and revalidated. Classification remains disabled. Backend durable assessments are implemented; README’s phase-five “pending” wording is stale and was not used as proof of absence.

The deck gives no numeric FPS, accuracy threshold or camera-scale requirement. Later CPU-only, chosen open-source app components and live operation are separate user constraints. The earlier 20 FPS goal and latest 30 FPS target are not numeric deck requirements; consistent 30 FPS was not established by prior tests. The local CPU path follows that direction without establishing blanket licensing or regulatory certification. The current one-active-USB-camera setup is a practical limitation; the deck specifies no numerical camera count, concurrency or resolution target. Site access, installation permissions, weather and field scheduling remain prerequisites outside this software index. Deck sample counts/speeds/peak windows are illustrative; Thursday–Saturday is recommended, and the seven-day schedule concerns per-location field work rather than software development.

## What closes the gaps

Proposed sequence: define counting/taxonomy/time-window rules and a representative reviewed dataset; validate passage/movement events and classification; implement interval/peak calculations and calibrated speed; generate reconciled diagrams, PDF and Excel/CSV from the same study snapshot; then complete authorised 72-hour field collection and independent QA. This is sequencing advice, not newly authorised implementation.

Core source evidence: backend models.py:85/98/159/177 (scaffold), registry.py:317/393 (track totals/read API), assessments.py:101/145/164 and persistence.py:467/518 (durable assessments); frontend App.tsx:247 (no recording/movement counts), RegistryPanel.tsx:439/455 (not classified/track limits), and api.ts:219–272 (current API surface). Full scoring and role handoff are in scoring.json and team-status.json under the assessment output directory.

This assessment is read-only: no product/config/database changes, camera starts, test reruns, benchmarks, installs, paid calls, external messages, deployment or commits. Previous 211 application tests and 3 cleanup checks are existing software evidence, not new assessment execution. Root’s read-only status check found API/database/relay healthy, camera and analysis stopped, no worker PID, CPU requested and classification disabled.

All 18 roles completed bounded contributions. Peripheral roles returned applicability/claim limits; they did not pretend to execute missing field or runtime checks. Final independent Reviewer found no remaining actionable inconsistency in the corrected assessment. Findings do not establish study acceptance. This assessment is complete at the stated read-only level.

