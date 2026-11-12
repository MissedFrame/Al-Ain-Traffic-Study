# Real traffic video passage test — 2026-11-09

**Test completed; physical counting accuracy remains partial.** All 285 source frames underwent actual CPU detection/tracking. Five certain visual-reference passages match distinct saved events. Six events are stored: the additional pickup-component event remains unscored, not a sixth validated whole-vehicle passage.

## Review the evidence

- [Playable annotated H.264 video](<C:/Al Ain Traffic Data Collection/output/vision/traffic-video-passages-2026-11-09/annotated-review-h264.mp4>) · [crossing stills](<C:/Al Ain Traffic Data Collection/output/vision/traffic-video-passages-2026-11-09/saved-crossings.jpg>) · [pickup fragmentation](<C:/Al Ain Traffic Data Collection/output/vision/traffic-video-passages-2026-11-09/saved-crossing-6.jpg>)
- Normal API totals: [November 8](http://127.0.0.1:8000/api/counting-lines/6b3f24b6-b466-47d3-9e91-5bd65373a7f7/totals?date=2026-11-08) and [November 9](http://127.0.0.1:8000/api/counting-lines/6b3f24b6-b466-47d3-9e91-5bd65373a7f7/totals?date=2026-11-09)
- [Runnable scoped PostgreSQL SQL](<C:/Al Ain Traffic Data Collection/output/vision/traffic-video-passages-2026-11-09/dba/scoped-readback.sql>) · [independent results](<C:/Al Ain Traffic Data Collection/output/vision/traffic-video-passages-2026-11-09/dba/readback-result.json>)

The test video camera is intentionally inactive. The main PassagePanel still follows the active USB camera, which remains stopped and has no counting line. The video line will **not appear in that panel**. No dashboard selector/override was added; annotated file/stills and normal API/PostgreSQL results provide the demonstration.

## Actual run and timing

Existing authorised input: output/vision/youtube-goeU8KsBkcE/sample.mp4, 11.886875 seconds, 285 frames, 720×1280. Geometry was frozen before inference: finite directed line (.08,.65)→(.92,.65), bottom-centre anchor and existing stability/deadband rules.

Runtime: YOLOv8n FP32/input 640, OpenVINO CPU, six performance cores, one serial request/stream, motion_v2. Successful processing independently verified 285 decoded frames and reported 18.90 frames/s including decode, tracking, annotation and encoding. This excludes later database import and is **not live FPS**.

The path was production_load_otvision/analyze_frame → real TrackWriter → PostgreSQL → normal API, without AnalysisSupervisor stdout transport. Because the normal offline reader uses processing time, this diagnostic adapter mapped decoded PTS to declared TESTCLOCK 2026-11-08T23:59:54+04:00. This is not the unknown recording date. Session ended_at uses actual execution wall time; do not infer video duration or coverage from session duration.

## Visual reference and unresolved quality

Two prediction-blind raw reviews and a fresh-context raw adjudication established five certain passages before model reveal. Original references and a separate pre-reveal omission correction remain preserved. Matching required one-to-one direction, ±0.5 seconds around the manual bracket, and consistent physical vehicle/line position.

The five certain matches are two downward and three upward car passages. No unmatched certain reference, duplicate match or class mismatch was found in that set.

**Unresolved P2:** one pickup is represented simultaneously by car 21(cab/front) and car 22(rear/load). Stored source 21 crosses at 11.420953 seconds, frames 274–275—roughly 0.3 seconds before the whole-body anchor. Timing tolerance alone cannot validate a fragment as a physical vehicle. This event remains unscored; the clipped right-endpoint MPV is also unscored, without a certain miss claim. No overall accuracy percentage, automatic merge/deletion, retuning or post-result geometry change is supported.

## PostgreSQL verification

DBA independently used canonical events with PostgreSQL 18.6 date_bin/date_trunc in a read-only repeatable-read transaction, deriving buckets without API-supplied boundaries. All 242 quarter-hour/hour/day buckets, directions, classes, coverage and bounds agreed with the API.

| Synthetic Dubai date | Nonempty quarter/hour | Stored events | Down/up | Frames |
|---|---|---:|---:|---:|
| 2026-11-08 | 23:45 /23:00 | 4 | 2/2 | 144 |
| 2026-11-09 | 00:00 /00:00 | 2 | 0/2 | 141 |

All six stored labels are generic car. Coverage remains partial; these are not complete 15-minute/hour/day or overnight survey totals. The second date includes the unscored component event.

All 285frames persisted; exact 285-frame replay left event rows unchanged. Session closed with watermark 285, pending/errors/drops zero and transient states zero. Retained video identities:

- camera 1abbeb22-18b5-472c-89ec-b712cdd5b491
- line 6b3f24b6-b466-47d3-9e91-5bd65373a7f7
- session 04e51713-f27b-454e-9204-331b86f526c0

## Preservation and completion

Original primary-key row contents across 25 tables—including 129 tracks, 10 sessions and five models—remain unchanged as checked row-digest subsets. New tagged records are retained intentionally: global totals 148 tracks/11 sessions/six models, including 19 video-test tracks and one new session/model. This is not whole-database equality.

Backend regression tests passed 159/159, zero skips, 18.656 seconds. Archived harness diagnostics distinguish missing PyAV stream-frame metadata and a coverage-readback field error from the successful run; correcting readback did not create another session/import.

Final root verification at 2026-11-09T22:06:46Z confirms healthy API/database/relay, USB selected/stopped/no USB line, unchanged configuration/source hashes, pending/ingress/journal zero, no inference/FFmpeg worker or temporary schemas/restore databases. All 18 bounded role passes and final QA/Reviewer checks are complete. CUA was available but unused; no cloud connector, paid call, install, GPU, USB capture or production-code change occurred.

Key records in this output directory: inference-result.json, persistence-result.json, totals-api.json, dba/report.md, manual-reviewer/adjudication.json and post-reveal-review.md, qa/report.md and saved-comparison.json, final-runtime-verification.json. Integration/storage/calendar: **PASS**. Physical whole-vehicle accuracy: **PARTIAL**; no live-camera, dashboard-video or representative field-accuracy claim.
