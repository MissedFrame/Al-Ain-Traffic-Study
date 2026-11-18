# Experimental CPU section-speed tracker

Speed is **disabled by default**. The physical USB camera remains manual-start.
This feature measures **average speed between two interior gates**, not an
instantaneous speed and not first/last visibility in the image.

## Data flow

1. PyAV decodes the original presentation timestamp (PTS) and rational time base.
   Offline replay keeps the source clock even when CPU processing runs slower
   than playback. Live media has a separate source epoch; missing/regressing
   timestamps invalidate the pending traversal. API receipt time is only freshness.
2. OpenVINO CPU detection and the motion tracker provide currently observed,
   confirmed motor-vehicle boxes. The normalized bottom-centre is a road-contact
   proxy. People and bicycles do not generate study speed measurements.
3. The pure Python speed engine observes a stable side change through finite
   gate A, then B (or B, then A). Gate endpoints and tangent touches are excluded.
   It estimates each crossing time between the
   adjacent observed frames and calculates `km/h = 3.6 × metres / seconds`.
4. The worker draws TEST gates and a completed section-average speed. The API
   validates the clock, experimental status, calibration, duration, arithmetic,
   timing bounds, and evidence hash. Live analysis shows the latest completed
   section estimate for a currently observed track; it is not instantaneous speed.
5. Metadata travels through the existing bounded SQLite outbox and PostgreSQL
   frame transaction. `speed_measurements` retains calibration and both crossing
   brackets. Exact retries are no-ops; changed evidence for an existing traversal
   raises an explicit conflict, including retries of an already committed frame.
   Update/delete triggers protect history. No images are put in this table.

## Calibration and enabling

The JSON example at `config/examples/speed-calibration.TEST-ONLY.json` is **only
for the supplied intersection Short**. Its 10 m distance is invented for testing.
Its two image lines cover an intersection with different vehicle paths and do
not define one physically calibrated road section. **Never use these readings
as actual vehicle speeds or apply this example to the USB camera.**

An explicit calibration file requires:

- `calibration_id`, positive integer `version`;
- disjoint `gate_a` and `gate_b`, each `{ "start": [x,y], "end": [x,y] }`, normalized
  coordinates strictly inside the frame;
- positive `distance_m`, `max_gap_s`, `max_traversal_s`;
- draft/test-only status. The engine always forces field acceptance to false.

For a real location, independently measure the distance along each applicable
vehicle path, verify a fixed camera and contact-point geometry, and choose/test
gap limits against the available source timing. A single distance is inadequate
for different turning paths. These are calibration requirements, not automatic
approval or a numerical accuracy promise.

For an explicitly configured camera, set `ANALYSIS_SPEED_CALIBRATION` to that
file's absolute path in the local environment and restart the API. On explicit
Start, the API binds the registered camera UUID. The worker reads and pins the
file once per process/session. No calibration is automatically created or enabled.
The CLI equivalent is `--speed-calibration FILE --speed-camera-id UUID` alongside
the normal CPU worker flags. Invalid calibration fails startup clearly.

## Quality and statistics

Unconfirmed, missing, predicted-only, or unsupported tracker observations cannot
produce a speed. Missing observations, label changes, source epochs, invalid
clocks, excessive PTS gaps, long traversals, and capacity evictions invalidate
pending evidence. A track first seen between or beyond the gates does not get an
invented entry crossing. Genuine completed return traversals can be separate
samples; detector identity splits cannot be proven to be different vehicles.

All numeric results are experimental. Image-linear interpolation has perspective
error; bottom-centre boxes, occlusion and tracking affect the position estimate.
Timing bounds describe **crossing brackets only** and exclude distance, geometry,
and identity errors. Missing speed is null/unavailable, never zero.

`GET /api/cameras/{camera_uuid}/speed-measurements?session_id=UUID&calculation_sha256=HASH`
returns complete experimental samples plus sample count, arithmetic mean, and
linear P85 (`(n-1)*0.85`). Optional `direction=a_to_b` or `b_to_a` narrows the
population; omit it only when pooling those directions intentionally. Empty
populations have null mean/P85. The diagnostic endpoint rejects more than 10,000
rows instead of returning silently truncated statistics. Camera, session and
calculation are explicit so incompatible calibrations are not accidentally mixed.
The main Live analysis panel shows saved sample count, mean and P85 for the
current camera/session/calculation, explicitly pooling both directions. It polls
every five seconds using `summary_only=true`, which fetches scalar speeds instead
of full crossing evidence. Changing sessions/calibration or stopping the feed
clears the displayed scope. A failed poll hides the old values and shows an error.
Authority acceptance criteria and independent speed ground truth remain required
before survey use. This endpoint does not replace the survey release gate or
automatically insert experimental speeds into approved report exports.

The separate [study reporting integration](LIVE_SPEED_REPORTS.md) includes saved
measurements in draft PDF, Excel and CSV packages through a complete frozen
PostgreSQL snapshot. It preserves experimental status and labels the database
ingestion-time selection; physical speed validation and field acceptance remain
open.

## Replay and tests

`output/implementation/speed-tracker-2026-11-12/run_video_demo.py RUN_FOLDER`
reuses the user-supplied cached Short. It runs the real CPU worker and normal
supervisor/API/writer against a disposable PostgreSQL schema and a private outbox.
It never opens USB/RTSP or writes normal public study history. A bounded review
page at `http://127.0.0.1:18082/speed-review` displays retained annotated frames,
actual measurements, scoped statistics and persistence evidence. The schema is
removed after the writer/process exits; JSON reports and annotated frames remain.
No footage is approved for model training by running this diagnostic.
