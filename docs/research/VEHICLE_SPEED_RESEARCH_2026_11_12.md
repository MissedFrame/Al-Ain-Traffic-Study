# Vehicle speed research and implementation proposal — 2026-11-12

## Recommendation

Keep the current CPU detector and tracker. Add a calibrated, source-timed
two-gate speed measurement layer. Track each vehicle across two finite reference
lines inside a useful road area, then calculate its average speed over the
known road distance between them. Use road-plane mapping where lane geometry or
perspective requires it. This is a research recommendation; no live speed
producer, calibration or model was activated in this task.

The user's entry/exit idea supplies travel time. Absolute km/h additionally
requires real distance and trustworthy elapsed time. First detection and last
detection are unreliable physical endpoints: an object can appear partly hidden,
be born inside the view, lose its ID, or disappear behind a bus. Whole-image
boundaries also represent different road paths across lanes. Use intentional
measurement gates inside the image instead.

Tracking can still begin when the vehicle first becomes visible and continue
until it leaves. Start the speed timer only at gate A and finish it at gate B.
Leave a lead-in area for confirmed observations before A and usable visibility
after B; inset gates also reduce endpoint clipping. Do not retrospectively
invent an A crossing for a track first confirmed beyond it.

Think of a stopwatch between two measured road marks. The detector identifies
the vehicle; the tracker keeps that identity; geometry determines when the same
reference point crosses each mark; video timestamps supply the stopwatch.

\[
v_{\mathrm{km/h}}=3.6\frac{D_{\mathrm m}}{t_B-t_A}.
\]

Illustration only: a vehicle traversing a measured 20 m section in 1.2 s has a
section-average speed of 60 km/h. This does not describe its instantaneous speed
at either endpoint. FHWA distinguishes spot measurements from section travel
time measurements; its distance/time description supports the underlying
method, not a claim that this project has met an authority's accuracy standard.
([FHWA speed study concepts](https://highways.dot.gov/safety/speed-management/speed-management-eprimer-rural-transition-zones-and-town-centers/3),
[distance/time instrumentation example, §17.5](https://www.fhwa.dot.gov/ENVIRonment/noise/measurement/handbook.cfm))

## Exact project requirement

Business Analyst re-read the original 13-slide PowerPoint and compared every
slide's paragraph array with the retained extraction. Original SHA-256:
`b854e9cb4f607f9ebb076ad94d73f6783bd61daf0a25f7eb07a43f35bb511c2e`.

- Slide 3 paragraph 5: average and 85th-percentile speed results.
- Slide 10 paragraphs 1 and 3: mean of observed vehicle speeds and the speed at
  or below which 85% travel; the example uses km/h.
- Slide 12 paragraph 8: mean and P85 for all monitoring locations.
- Peak/off-peak comparison is context, without defined windows in the deck.
- Slide 5 requires approved viewpoints, calibration, time synchronization and
  accuracy/completeness checks. These are genuine acceptance dependencies.
- The study also requires 72-hour collection and reconciled PDF plus editable
  Excel/CSV outputs. Pedestrian/cyclist and plate/personal-data analysis are
  outside its stated scope; saving six generic tracking classes does not make
  every saved person/bicycle track eligible for the vehicle-speed population.

The deck does not select spot versus section speed, a per-class speed breakdown,
speed time buckets, sample minimum, error tolerance or percentile estimator.
Those are decisions or proposed extensions, not hidden requirements. Do not
automatically import a free-flow-only filter from a different speed-limit study:
the deck refers to observed vehicle speeds. Local approval of the measurement
method and sampling population remains necessary.

Evidence: [requirements role](../../output/research/vehicle-speed-2026-11-12/roles/business-analyst.md).

## Compared approaches

| Approach | Physical reference / cost | Fit and decision |
|---|---|---|
| First-to-last visibility at frame edges | Still needs metric road geometry; fragile visibility/identity endpoints | Keep as diagnostic dwell time. Do not label it km/h without a calibrated path and valid endpoints. |
| Two finite gates and independently measured road distance | Per-camera, lane/direction-appropriate distance; existing tracks and light geometry | Recommended first implementation for a controlled straight section. It is section-average speed. Validate crossing interpolation and retained-population bias. |
| Road-plane homography with gates or trajectory positions | Measured road-plane coordinates, suitable planar region, lens/pose checks | Useful for perspective, multiple lanes and geometry-aware interpolation. Transform track points, not a second full video stream. Curved paths need path distance; slopes/grade changes can require separate regions or a richer model. |
| YOLOv6-3D research pipeline (2025) | New 3D detector/calibration integration and separately reviewed assets | Strong research comparator; not a ready CPU replacement for this project. |
| Vehicle-template/keypoint approach (2026) | New keypoint model/flow; vehicle-size priors replace road references | Experimental alternative, not the default for a mixed LV/MV/HV fleet. |
| Generic Ultralytics SpeedEstimator | Configured FPS and one metres-per-pixel scalar | Helpful example, but its current assumptions do not match this sampled, perspective-sensitive pipeline. |

OpenCV describes a homography as a mapping between planes. A metric road-plane
mapping needs measured coordinates: perspective removal alone does not invent
metres. Its calibration example also accounts for lens distortion. Use at least
four well-distributed planar correspondences in general position (no three
collinear) for a general mapping, with additional
independent measured checks spread through the actual ROI. A bbox bottom-centre
is a practical road-contact proxy, not guaranteed wheel contact; validate it
across classes, lanes and positions. A whole-roof/centre point can introduce
height/parallax error. ([OpenCV 4.10 homography](https://docs.opencv.org/4.10.0/d9/dab/tutorial_homography.html))

### What the newer AI papers establish

The 2025 paper *Efficient Vision-based Vehicle Speed Estimation* reports strong
BrnoCompSpeed results using a modified YOLOv6/3D geometry pipeline. Its hardware
tables use GPUs/Jetson; they do not establish CPU throughput here. The authors'
repository declares GPL-3.0, requires a calibration file, and documents
CUDA/TensorRT testing. Public source availability does not establish all dataset
or weight permissions, or a tested OpenVINO export. Retain it as a later
controlled comparator rather than replacing the current detector now.
([paper](https://arxiv.org/html/2505.01203v1),
[author implementation](https://github.com/gajdosech2/Vehicle-Speed-Estimation-YOLOv6-3D),
[repository licence](https://github.com/gajdosech2/Vehicle-Speed-Estimation-YOLOv6-3D/blob/master/LICENSE))

The 2026 *Calibration-Free Vehicle Speed Estimation* paper uses a 36-keypoint
vehicle template with an assumed 3 m sedan wheelbase, plus a YOLO keypoint model
and optical flow. Its metric scale therefore still comes from a size prior.
It reports relative errors and edge-of-frame instability; that is directly
relevant to avoiding first/last visibility as endpoints. These are published
experimental results, not our measured accuracy. An author-distributed code and
weight licence was not established from the inspected paper. This is not a
verified open-source CPU drop-in or a substitute for measured site calibration.
([paper, methodology and experiments](https://arxiv.org/html/2608.16785v1))

The inspected Ultralytics v8.3.159 source, matching the installed version,
uses processed frame-count/FPS for elapsed time,
one `meter_per_pixel`, locks an early estimate and caps the displayed integer
speed. A constant image scale is unsuitable for general perspective, and a
nominal 30 FPS clock can bias a selectively analysed stream. Do not silently cap
an implausible measurement into an apparently valid speed; retain an invalid or
review status. This assessment concerns the inspected current implementation,
not every possible adaptation of it. The same core assumptions are also present
in the current upstream source inspected during this research.
([pinned official source](https://github.com/ultralytics/ultralytics/blob/v8.3.159/ultralytics/solutions/speed_estimation.py))

## Existing system: useful foundation and actual gaps

Architecture and Tech Lead inspected source without running camera/inference or
changing application code. Exact paths, line references and inspected hashes
are in [architecture](../../output/research/vehicle-speed-2026-11-12/roles/architect.md)
and [technical contract](../../output/research/vehicle-speed-2026-11-12/roles/tech-lead.md).

| Already implemented | Limitation for a live measured-speed feature |
|---|---|
| Generic CPU detection and motion tracking | IDs/boxes are not physical ground truth; reacquisition does not prove uninterrupted identity. |
| Offline rational-PTS clock and trajectory importer | Live RTSP PTS/time_base are currently discarded during materialization; live timestamp is decoder delivery time. |
| Backend frame validation and persistence | Allowlisted metadata also drops source timing; changing only the vision worker would be insufficient. |
| Offline finite-gate speed calculation, mean and linear P85 | Image-space time interpolation assumes linear image motion; there is no maximum elapsed-PTS-gap check. Current demos use synthetic distances. |
| Draft speed import into study files | Trace SHA is not proof that coordinates came from decoded source video. Extraction exclusions and crossing brackets are not fully retained durably. |
| PostgreSQL tracks and event infrastructure | Tracks retain latest bbox/state, not reconstructable timed trajectories. Nullable legacy speed columns have no inspected producer. |

The current motion tracker emits current observed detector boxes rather than
Kalman-only boxes. `confirmed` represents accumulated hits, not uninterrupted
visibility. Preserve that distinction and export explicit observation/continuity
semantics for speed eligibility; do not accept a reacquired mature ID blindly.

The current importer also uses whole trace/calibration document hashes in sample
identity. It is repeatable for exact bytes, but appending/reformatting a trace or
editing approval metadata can change identity/deduplication outcomes. A future
streaming measurement needs a stable traversal key plus separate immutable
calculation/evidence revisions. Current passage counts must remain independent
of whether a speed can be estimated.

Replay-safe keys cannot repair a tracker identity switch or merge fragmented
IDs into a proven physical vehicle. Keep ambiguous traversals unresolved or
adjudicated. Do not stitch across an occlusion simply to increase the number
of numeric speeds.

## Proposed live data flow

```mermaid
flowchart TD
    INPUT[FFmpeg and MediaMTX live stream] --> DEC[PyAV decode: retain PTS and time base]
    DEC --> CLOCK[Validate source epoch and elapsed clock]
    CLOCK --> AI[Existing CPU detector and tracker]
    AI --> OBS[Confirmed current observations and continuity]
    CAL[Versioned measured calibration and gates] --> SPEED[Bounded two-gate measurement state]
    OBS --> SPEED
    SPEED --> QUALITY[Estimate plus crossing evidence or exclusion reason]
    QUALITY --> JOURNAL[Existing durable persistence pattern]
    JOURNAL --> DB[PostgreSQL measurement history]
    DB --> UI[Live preview and study mean/P85 exports]
```

All new nodes are proposed responsibilities, not a claim that the live path is
already implemented. Keep detection on the original image and map only needed
anchor coordinates. The initial component can share the ordered post-tracking
path; a new detector, GPU runtime, subscription or distributed platform is not
required by the chosen mathematics.

### Clock and continuity contract

Carry integer source PTS and rational time_base through decoded frame,
materialization, inference, backend validation and the consumer. Use differences
within one validated source epoch for elapsed time. Keep UTC/site-time mapping
separate for report bins. PyAV and FFmpeg define presentation timestamps in
time-base units; these are media presentation times, not automatically verified
camera exposure times. Validate the real capture→encoder→relay cadence,
duplication/drops and restart behaviour before calling the clock physically
accurate. Never substitute inference FPS, browser time or API receipt time.
([PyAV timing](https://pyav.org/docs/stable/api/time.html),
[FFmpeg AVFrame](https://ffmpeg.org/doxygen/trunk/structAVFrame.html))

Invalidate a pending traversal on incompatible timestamp reset/jump, source
epoch/session/calibration change, ambiguous ID continuity or unacceptable
observation gap. Retain missing/invalid clock reasons. CPU frame replacement can
preserve real elapsed time if source timestamps survive, but cannot reconstruct
an unseen gate crossing or guarantee identity. The existing strict offline
gap policy must not simply be relaxed to manufacture higher live coverage.

For the 72-hour requirement, test clock wrap/rebasing explicitly. RTP has a
32-bit timestamp and H.264 RTP uses a 90 kHz clock: its modulo period is about
13.26 hours, with the first wrap dependent on the initial value. Decoded FFmpeg
PTS may already be unwrapped; do not treat raw RTP ticks and decoded PTS as the
same representation or reset a valid source unnecessarily. This is a proposed
boundary test, not a claim that the current decoder fails at wrap.
([RFC 3550 §5.1](https://www.rfc-editor.org/rfc/rfc3550.html#section-5.1),
[RFC 6184 §5.1](https://www.rfc-editor.org/rfc/rfc6184.html#section-5.1))

### Geometry, evidence and database proposal

Pin camera pose/resolution/crop, gate endpoints, applicable lanes/directions,
reference anchor, measured distance/path, physical reference record and
calibration revision at traversal start. Camera movement/zoom or incompatible
crop invalidates the calibration. Do not infer standard lane-marking lengths or
typical vehicle lengths as surveyed facts.

Retain both gate crossing brackets: observed anchor coordinates, source epoch,
frame identifiers, rational PTS/time bases, interpolation method, gap/continuity
diagnostics, calibration/algorithm versions, computed travel time, distance,
speed and exclusion/status. Timestamp interpolation in image coordinates is an
approximation under perspective. World-plane interpolation can improve that
model where the calibration is valid; short source gaps and independent error
validation remain necessary.

Root checked one analytical constant-speed projective example, without traffic
video: true 36 km/h over a 20 m section yielded 38.57 km/h from image-coordinate
interpolation with 2 s observation gaps, versus 36.0015 with 50 ms gaps. Correct
world-coordinate interpolation recovered 36 in both cases. This demonstrates
why gap/geometry checks matter and why small image interpolation need not have
large error; it is not a measured field error or a universal gap threshold.
[Reproducible analytical fixture](../../output/research/vehicle-speed-2026-11-12/root/interpolation_illustration.py).

Propose an immutable speed measurement history using the existing SQLAlchemy /
PostgreSQL / durable outbox conventions. A stable observation identity should
include camera + source session/epoch + track + traversal ordinal + measurement
zone. Store calculation revisions/evidence separately; retrying the same payload
is a no-op and conflicting payloads are explicit. Recalculation must not add a
second vehicle to N. Genuine return traversals can have distinct ordinals and
directions; they are not proof of unique physical vehicles. Exact schema and
migration belong to a later implementation task.

## CPU and timing-error evidence

Root ran a bounded research microbenchmark in the existing CPU environment:
Windows 11, Python 3.12.13, OpenCV 4.10.0, NumPy 1.26.4, one OpenCV thread,
OpenCL disabled. Each size ran 2,000 batches. It mapped synthetic points and
calculated simple coordinate velocities; no camera, model, video, service or
database was accessed.

| Points per batch | Median | P95 |
|---|---:|---:|
| 10 | 0.0057 ms | 0.0059 ms |
| 100 | 0.0069 ms | 0.0088 ms |
| 500 | 0.0120 ms | 0.0153 ms |

The predefined research criterion, median under 1 ms for 100 points, passed.
This supports light coordinate arithmetic on this PC. It excludes gate state,
validation, serialization, persistence and the full producer: it does not prove
unchanged application FPS, 20/30 FPS operation or physical accuracy.
[Reproducible script/results](../../output/research/vehicle-speed-2026-11-12/root/geometry_cost_and_error_budget.py).

The following arithmetic example assumes true speed 60 km/h and **assumed**
travel-time error ±50 ms (e.g. two gate errors each ±25 ms). It is not measured
camera error or a guarantee from 20 FPS. Distance/calibration, bounding-box
jitter and identity errors are omitted.

| Measured section | True travel time | Estimated-speed range from that assumed timing error |
|---|---:|---:|
| 5 m | 0.30 s | 51.43–72.00 km/h |
| 10 m | 0.60 s | 55.38–65.45 km/h |
| 20 m | 1.20 s | 57.60–62.61 km/h |
| 40 m | 2.40 s | 58.78–61.28 km/h |

Longer spans reduce this relative timing sensitivity but increase occlusion,
tracking exposure and the difference between section-average and local spot
speed. Select span/gap policy from actual FOV, speed range and an agreed error
budget; there is no universal acceptable distance or FPS in the PowerPoint.
Systematic distance-scale error does not disappear by collecting more vehicles.

## Validation and release plan

| Work package | Small complete outcome | Acceptance evidence needed |
|---|---|---|
| 1. Measurement specification and calibration draft | Chosen section/spot meaning, per-location measurement geometry, distance/reference and decision register | Project owner approves measurand, population and accuracy target; measured references exist. UI may prepare drafts without claiming field approval. |
| 2. Source timing foundation | Versioned PTS/time-base/epoch envelope preserved end-to-end, explicit observation continuity | Deterministic clock propagation, variable spacing, dropped/duplicate/reset timestamps and reconnect tests; independent capture cadence validation. |
| 3. Bounded offline geometry experiment | Auditable gate brackets, interval bounds, geometry-aware interpolation and traversal identity | Known-world synthetic projective trajectories, sparse/gapped/occluded tracks, curves/returns/ID switches, trace re-import and calibration-revision tests. Synthetic success is software evidence only. |
| 4. Live producer, persistence and UI | Existing CPU tracks generate measured-speed candidates and reasons; immutable PostgreSQL records and honest live state | Replay/duplicate/conflict/crash/recovery tests, count independence, bounded resource checks and combined-load CPU comparison. Camera stays opt-in. |
| 5. Physical validation and study outputs | Independently referenced per-vehicle accuracy, coverage and calibrated location mean/P85 | Matched reference observations across relevant lanes/classes/lighting/traffic states; report error distribution, bias, coverage and rejected/censored populations. Accepted field thresholds are still undefined. |

These are dependencies, not an unconditional serial build. The calibration
draft and bounded offline experiment can be prepared together using the existing
offline source clock; they need not wait for cross-layer live timing work.
Source-clock propagation is mandatory before a live producer. No branch creates
physical truth or permits study acceptance without the independent evidence.

Reference speed must correspond to the same measurement meaning: a radar spot
speed is not automatically the same as average speed across an accelerating
section. BrnoCompSpeed provides a useful independently measured research
benchmark, but current author instructions require contacting the dataset
maintainers; old archive commands do not establish current access or commercial
permissions. No dataset was downloaded or contact made. Its published viewpoint,
traffic and calibration conditions also do not certify Al Ain operation.
([dataset authors/evaluation code](https://github.com/JakubSochor/BrnoCompSpeed),
[dataset paper](https://arxiv.org/abs/1702.06441))

Software edge cases include first appearance after gate A, last observation
before B, false detections, unconfirmed/reacquired/switched IDs, boundary touch,
repeated crossings, stopped/accelerating vehicles, overlapping brackets,
perspective/grade, class/anchor differences, time-base changes, PTS jumps,
frame replacement, numeric overflow/nonfinite inputs, exactly-once replay,
calibration change mid-traversal and insufficient physical evidence.
Define arrival-on-gate, tangent-touch and touch-then-return eligibility explicitly:
a half-open arithmetic convention prevents double counting an exact point but
does not itself decide what constitutes an accepted physical traversal.

The supplied YouTube clips can test software mechanics and visible tracking.
They lack an approved measured road reference and independent speed truth;
editing/playback speed is also not verified as capture time. They cannot prove
correct physical km/h or accepted LV/MV/HV speed results.

## Statistics and decisions still needed

Compute each accepted traversal's estimate once, then derive mean/P85 from the
same declared population. Do not average frame-level speed labels or add
overlapping zone results as independent vehicles. Show eligible/accepted N,
exclusions/incomplete traversals, measured coverage, method, location,
calibration revision and available class labels. Observation-level exclusion
counters must not be summed into a vehicle denominator.

For validation, freeze an independent inventory of eligible physical passages,
the subset with valid reference speeds, candidate outputs and one-to-one matched
candidate/reference pairs. Compute paired speed error on matched pairs and
report both reference and candidate coverage. A highly accurate result on easy,
complete tracks does not establish mean/P85 for all observed traffic. With no
accepted model for missing speeds, a confidence interval around that retained
subset does not remove selection bias. Validate relevant failure strata rather
than discarding them silently.

The project currently uses a linear percentile calculation; the deck does not
specify that convention. A section-speed arithmetic mean is not automatically
the harmonic/space-mean corridor metric: equal-distance traversals at 40 and
80 km/h have arithmetic mean 60, while distance divided by average travel time
gives 53.33 km/h. Separate definitions explicitly before publishing. Pool means
using underlying sample counts, and do not average location/bin P85 values.
Speed without a defensible measurement remains unknown, not zero.
Missing/unvalidated LV/MV/HV classes remain separate from generic detector
labels. Class-specific breakdowns and new time buckets are optional proposals.
The study classifier is not needed for distance/time arithmetic. Eligibility
still needs an explicit motor-vehicle definition and treatment of uncertain
generic labels; saved person/bicycle records are not pooled into vehicle speeds.

Before implementation/release, the consequential owner decisions are:

1. Is average speed over a declared short section acceptable for the requested
   location speed statistics, or is a spot-speed method required?
2. What measured physical references and independently matched speed/timing
   evidence can be provided for each actual camera location?
3. What error/coverage/sample criteria and percentile convention will be used?

These are not barriers to preparing timing/calibration tools; they prevent
unapproved physical-accuracy or project-compliance claims. The recommended next
implementation package is the measurement specification/calibration draft plus
bounded offline geometry/evidence experiment. Prepare live source-clock
propagation in parallel or next, before enabling a live measurement producer.

## Evidence boundaries

The full-team ledger and per-role contributions are in
`output/research/vehicle-speed-2026-11-12/`. Role source inspections, primary
research and the isolated arithmetic/CPU experiment are distinct evidence.
They are not an installed speed model, live-speed demonstration, field study,
accuracy certification or approval to train on the supplied videos.

The preceding relay repair is separately completed and documented in
`output/diagnostics/relay-resolution-2026-11-11/FINAL_REPORT.md`: 52 automated
regressions, real RTSP/HLS tests, independent review/QA and unchanged Windows
security. The user's brief manual camera test is recorded there; the camera and
analysis were stopped again. Speed research added no runtime feature.
