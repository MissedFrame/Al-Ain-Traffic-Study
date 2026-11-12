# Motion tracking and confirmed persistence — 2026-11-06

The default live tracker is now the application's `motion_v1` tracker. OTVision still supplies the detector integration; detection uses the same YOLOv8n FP32 ONNX model, 640 input size, 0.25 detector threshold and 0.45 NMS threshold. OpenVINO explicitly targets CPU with four inference threads. No CUDA, GPU, new model weights or appearance recognition are used.

## Association and lifecycle

`vision/motion_tracker.py` uses constant-velocity Kalman prediction and SciPy's global Hungarian assignment. One tracker handles the six supported classes, with strict class gates and one-to-one associations. Confirmed tracks have priority over tentative candidates. Box size, overlap and motion residual gates reject implausible matches. Reacquisition after a gap longer than 0.25 seconds also requires overlap with the predicted box and a conservative position residual, reducing mistaken joins to a different entrant.

For observations separated by at most 0.12 seconds, strong overlap (IoU at least 0.38, matching the old tracker) with the last real box can rescue a match rejected by the position covariance gate. This addresses abrupt box changes for partially visible objects. Class/size gates and global assignment still apply; this exception does not extend the long-gap recovery gate. These settings are included in model-version provenance.

- A track becomes confirmed after three real detections. Earlier sightings appear as tentative in the dashboard but do not create PostgreSQL rows. On confirmation, first-seen time/frame and the absolute observation count include those earlier detections.
- Confirmed tracks remain eligible for a plausible match for up to 1.5 seconds after their last observation. Tentative tracks expire after 0.3 seconds. This uses elapsed time rather than an assumed frame rate.
- The tracking confidence floor remains 0.27, matching the previous OTVision IoU tracker's secondary threshold. The detector threshold remains 0.25.
- Predictions assist matching only. They are not emitted or saved as detected observations.
- Explicit expired IDs close saved rows at the last real sighting. Motion mode no longer closes rows after 11 missed frames, which could previously split a short occlusion. Stop/failure still closes the session.
- IDs are qualified by the analysis session and never recycled within that session. Restart creates a new session.

`backend/src/traffic_api/analysis.py` validates lifecycle metadata before the background SQLite/PostgreSQL writer accepts it. Absolute hit counts and committed-frame checkpoints make replay idempotent. Closed tracks cannot reopen. Existing schema constraints, bounded queues and retry behavior remain in place. Model-version provenance distinguishes `motion_v1` from the old tracker.

No historical tracks are merged or deleted. Saved totals count confirmed track segments, not unique physical people or vehicles across visits.

## CPU and rollback

The only direct dependency added to the two CPU project manifests is SciPy 1.17.1 (BSD-3-Clause), which was already installed in the locked environments. No neural re-identification model or new runtime service is needed.

The default is `ANALYSIS_TRACKER=motion`. To compare with the old tracker, set `ANALYSIS_TRACKER=iou` in the existing local `.env` and restart the API. API restart returns capture to stopped; Start explicitly creates a new session. This selects the old per-class OTVision IoU association and its legacy persistence lifecycle. It does not switch the inference provider or modify old rows.

## Validation

- 47 vision tests and 57 backend tests passed, with the PostgreSQL integration tests enabled against isolated temporary schemas. The frontend production build passed.
- Identical synthetic fast-motion boxes yielded 18 IDs with the old IoU tracker and one ID with the motion tracker. A 0.67-second occlusion yielded two IDs with IoU and one with motion. Selected crossing and different-entrant controls were also checked. These are controlled regression examples, not a field accuracy score.
- A full CPU model-to-writer test processed 40 fixture frames into an isolated PostgreSQL schema: seven confirmed tracks and 262 real observations, with no dropped events or pending writes at completion. Test data was removed with the isolated schema.
- Final tracker-only timings on this PC were approximately 2.32 ms median / 2.78 ms p95 for 20 objects, and 18.42 / 21.02 ms for 100 objects. Measurements were taken with capture stopped. Last-box conversion is computed once per track, and the fallback overlap calculation runs only when the motion gate needs rescue. Inference, encoding and storage add their own costs. Dense scenes can reduce total throughput; 30 end-to-end fps is not established for 100 concurrent objects.
- The initial user-authorized USB movement sampling window measured 24.68 analyzed fps and 29.83 decoded-source fps over 44.49 seconds, with no restarts, persistence errors or dropped events and at most one pending event. A second window averaged 24.41 fps over 59.49 seconds. The 2 Hz sampled frames contained no objects, but a database audit found brief detections between polls. Thus these samples do not validate live movement continuity. Earlier tests at 27.7 fps used a different time window and do not establish a controlled regression measurement.
- An interim audit of the first new live session found 18 confirmed person-track segments with 312 observations. Some segments were short and adjacent in time; duplicate physical identities remain possible. One ID accumulated 105 observations over 4.5 seconds, but no ground-truth identity annotation was available. More detections followed; this is an interim snapshot, not the final session total.
- A subsequent 40.03-second high-frequency metadata sample covered 1,029 distinct analyzed frames and averaged 25.78 received fps. It observed five person IDs: three confirmed IDs matched PostgreSQL rows with 63, 16 and 17 observations, and two one-hit tentative IDs correctly had no saved row. Session closure was also verified before restarting capture to load review fixes. Several IDs still occurred in a short interval; the camera mostly showed the ceiling with a person only partially visible. Live fragmentation has not been eliminated or measured against ground truth.
- All 48 pre-existing track rows were checked using a full-row SHA-256 snapshot before and after the changes; their content was unchanged.
- Replaying the captured boxes from a fresh tracker state exposed extra IDs from partial-box jitter. Before the recent-overlap correction, motion emitted four IDs (two reaching three observations); afterward it emitted three (two reaching three observations). Legacy IoU emitted two IDs, both reaching three observations. The final candidate leaves its third ID tentative and does not show fewer confirmed identities than IoU on this particular trace. Replay begins without the live tracker's earlier history and uses sampled metadata, so these counts differ from the original live IDs. No ground-truth identity or accuracy score is inferred from ID counts alone.

Review also added protection against degenerate/out-of-frame boxes and backward capture-clock changes. Invalid boxes are skipped; motion output uses the same nondecreasing effective UTC timestamp as its lifecycle metadata, keeping first-seen and frame-time validation consistent through a clock correction.

Metadata-only diagnostics and logs are under ignored `output/vision/tracking-improvement/`. No video or images were recorded for these checks. See `live-movement.json`, `live-detailed.json` and `live-row-match.json` for the separate live USB measurements and database checks, rather than extrapolating from tracker-only timings. After the final controlled Stop/Start, the camera is running with the hardened motion worker and `OpenVINOCPU`; startup itself continues to require explicit Start.

## Limits and next validation

This is motion-based association, not recognition of an individual person or vehicle. A long exit, restart, class-label change, abrupt unpredictable motion or ambiguous full overlap can produce a new ID or mistaken association. Keeping IDs alive longer trades fragmentation for increased false-join risk; increasing the timeout alone is not an accuracy improvement. The class gates deliberately avoid merging, for example, a person track and bicycle track.

Validate on representative Al Ain road footage with annotated identities and report ID switches, fragmentation, IDF1/HOTA and false joins alongside actual end-to-end CPU FPS. Test crossings, queues, night views, partial occlusions and camera vibration. The current generic labels and track totals still do not implement calibrated speed, directional movement counts or validated LV/MV/HV study classes.
