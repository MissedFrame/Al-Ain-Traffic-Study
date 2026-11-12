# Actual traffic video turning test — 2026-11-10

**The actual CPU test and storage/reporting path ran successfully. Physical counting accuracy is partially verified:** four certain whole-vehicle movements matched once each; two additional saved events remain unscored. Independent QA and final runtime preservation checks passed within the scope below.

## Actual result and demonstration

The existing local Short, `output/vision/youtube-goeU8KsBkcE/sample.mp4`, supplied all 285 frames over 11.886875 seconds. Actual YOLOv8n/OpenVINO CPU detection/tracking used six performance threads, one serial request and the unchanged model/profile. Recorded 15.53 offline FPS includes decode, annotation/JPEG sampling and video encoding; median pure analysis was 38.73 ms. This is not live FPS or an isolated turning-overhead benchmark. The H.264 review contains 285 frames.

Real TrackWriter→PostgreSQL stored six ordered events, all generic `car`: **Left 3, Through 2, Right 1**. Routes: S→W 2, N→S 1, S→E 1, E→W 1, W→N 1. Independent DBA ran 30 read-only checks and reconciled all 121 quarter-hour/hour/day API buckets against independently derived SQL entry-time aggregation: zero mismatches. Coverage 285, watermark 285, session tracks 19, remaining turning states 0. Root verified exact replay left event identities and coverage unchanged; DBA did not independently replay.

Normal React UI selected the inactive FILE camera, frozen revision/date/hash and displayed total 6 across four approach SVGs/twelve routes. Its dedicated browser performed reads only and did not activate/start capture. See [actual diagrams](../output/playwright/traffic-video-turning-2026-11-10/actual-turning-diagrams.png), `browser-proof.json` and `dba/report.md` in the test packet.

## Blind physical reference and comparison

A fresh-context Reviewer inspected only raw frames and frozen gates before any predicted turning events were generated/read. The sealed reference SHA256 is `0ba42c27a468491e84171d8f47dbbc129362b8b8d783a1ce993d0ecd2f5b427b`; it remains unchanged. Eight moving identities were uncertain/clipped/incomplete, outside the certain-reference denominators.

| Certain physical reference | Saved source | Route/turn | Entry→exit PTS(s) |
|---|---:|---|---|
| Silver MPV |2|S→W, Left|2.520511→6.403880|
| White compact crossover |5|N→S, Through|3.948061→5.937896|
| White sedan |7|S→E, Right|4.760339→5.598776|
| White wagon with green side marking |12|S→W, Left|6.748709→10.873402|

Each certain vehicle matched one saved event with correct route and entry/exit times inside its sealed raw brackets; no certain miss, wrong route or duplicate was found. DB/observation frames are one-based, raw reference images zero-based. The scorable subset therefore contains Left 2, Through 1 and Right 1; it does **not** establish that only four true movements occurred.

Source 1 (W→N/Left) remains unscored because right-edge clipping and an N-endpoint box crossing do not independently establish a physical left bend. Source 11 (E→W/Through) has a numerically plausible entry across a 0.2085 s gap, but independent entry certainty remains limited by clipping/endpoint proximity. Predicted boxes cannot upgrade blind truth after reveal. Six saved versus four certain does not establish two false positives or precision. See `manual-reference/{reference.json,seal.json,post-reveal-comparison.json,post-reveal-comparison.md}`.

## Method, preservation and limits

Geometry was frozen before inference at configuration SHA256 `9eae4ad001eed1886098083a3b4b32367a63a7dbb57eda087b6c11fc9197ac45`. Operator labels N=upper-right, E=right edge, S=foreground, W=upper-left describe physical roads, not geographic bearings. No gates, thresholds, models or production code were retuned after results. Prior single-line passage references were not used as turning truth.

Original relative PTS maps to simulated TESTCLOCK 2026-11-10T08:00:00+04:00, not the unknown recording date. Events aggregate at entry time after valid exit confirmation; generic class comes from completion. Session `ended_at` is actual writer EOF wall time, so subtracting session timestamps cannot establish clip duration/coverage. This 11.887-second diagnostic has partial coverage only; all peaks correctly return `no_candidate`, meaning no eligible hour, not zero traffic. Generic `car` is not validated LV/MV/HV.

Root passed 46 targeted backend regressions in 7.461 s; an independent Unit Tester passed 17 pure-engine cases and checked the exact configuration digest. This is not a new 208-test run. All 18 canonical roles participated in bounded passes; QA final disposition and runtime preservation are recorded in `team-status.json` and `qa/report.md` for the completed test. Already checked [OTAnalytics ordered-flow semantics](https://opentrafficcam.org/OTAnalytics/usage/usage-ui/) and [FHWA 15-minute count guidance](https://highways.fhwa.dot.gov/sites/fhwa.dot.gov/files/Chapter_08-20251105.pdf#page=51) explain the method and why a short diagnostic cannot establish survey peaks.

Final 10:37:39 UTC guard verifies original-row digests preserved: baseline 148 tracks / 11 sessions / six models / six passages; tagged additions 19 tracks / one session / one model yield 167/12/7, while prior passage events remain 6. USB/capture/analysis remain stopped and active-model/environment/weights unchanged. Final independent QA (`qa/report.md`) verified the seal/hashes, all 285 frame timestamps, four certain matches and 121 API buckets and supports storage/API/UI consistency and the four certain matches; physical accuracy remains partial. Post-import rows/event IDs stayed unchanged, outboxes are empty, no temporary test schemas remain, migration e7 is unchanged, and the USB camera has no turning configuration. API/UI/database/relay remain available and the dedicated browser is closed. No installation, paid connector, external service, commit, deployment or extra camera capture occurred.




