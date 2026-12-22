# Compare vehicle profiles

Open **Start Al Ain Dashboard** in VS Code. In the local owner dashboard, select **Recordings → Compare vehicle profiles → Production vs experimental**. Pick an eligible saved recording, a demo, or **Both demos**. Select **Start comparison**. The source selector belongs to this experiment. **Process recording** uses revised UVH-26 matching automatically. The same rule applies to live UVH-26 estimates when enabled. Production keeps the existing tracker, single detector pass and temporal votes. The ordinary motorcycle class remains available.

Use the local Windows Studio setup from the [installation instructions](../README.md). Close other CPU and GPU intensive work before collecting timings. The owner may leave the page, return and expand the comparison panel to check progress. **Stop comparison** stops this job's workers. It leaves partial work in the job directory for diagnosis. The next start creates a new job.

The two simulated live profiles use OpenVINO and CUDA UVH-26. Playing both demos takes at least nine minutes plus startup, shutdown, verification and saved-track classification. **Include previous production** adds a third timed playback of each video and increases the minimum to 13 minutes 30 seconds. The recording profile below processes files at full speed.

## Recording default

**Process recording** in the local owner dashboard uses parallel preprocessing for the verified YOLOv8m 1280 FP32 CUDA profile. The CPU prepares one future frame while the GPU processes the current frame. The worker retains one chronological stream for detection, tracking and output. Its launch receipt includes `--recording-lookahead` and its ready event includes `recording_lookahead: true`. The serial path remains available for comparison. Live cameras, OpenVINO CPU recordings and earlier results are unchanged.

The default classification policy remains `uvh26_revised_matching_v1`, including its ordinary recovery pass. Supplemental recovery views, revised endpoint selection, recurring-class ranks and possible continuations are opt-in comparison features only. They never modify the saved automatic decisions.

## Coverage & speed for recordings

Choose **Coverage & speed · recordings** in **Comparison profile**. Choose **Both demos · 90 s and 180 s** or an eligible individual recording and select **Start comparison**. Both passes use parallel processing by default. The first profile applies production UVH-26 decisions and the review profile tests optional recovery. To repeat the earlier speed comparison, check **Use previous serial baseline**. That changes only the reference pass. The experimental tracker, motorcycle pass and previous matcher stay off.

Earlier `recording_coverage_v1` comparisons used serial production. Their saved results are displayed as a previous serial baseline. Version 2 records the reference choice explicitly. For both versions, the archive's `production` section is the reference, and the `lookahead` field identifies its actual preprocessing mode.

This comparison needs the CUDA recording and UVH-26 environments. Each source needs a completed revised matching run with its retained input, worker trace, trajectory and v5 classification receipt. A demo must match the saved video hash and frame count. If a source is missing, use **Process recording** on that MP4 first. Leave the GPU free for both passes. Wall time depends on the machine and includes separate worker launches.

### What the two passes do

The reference runs first on the short demo and second on the long demo when both are selected. Each pass performs fresh YOLOv8m 1280 FP32 GPU detection, tracking and UVH-26 inference. Both check every source timestamp, object ID, label, confidence, bounding box, observation state and track termination against the saved trace. Only after parity is established does UVH-26 score the verified saved geometry. A mismatch stops the comparison. The dashboard never applies an estimated label to a different path.

1. **Ordered lookahead.** One CPU worker prepares the next frame while CUDA processes the current frame. The same detector session, postprocessing and standard tracker consume frames sequentially. No downsampling or frame dropping is enabled.
2. **Recovery allocation.** Release a recovery image only if every target keeps its winner under every combination of present and absent recovery votes, even with adverse votes. Assign supplemental views to tracks with consistent but insufficient evidence. Keep the original recovery image budget, capped at 128.
3. **Temporal ranking.** Group alternative labels on the same detector query within each frame. Require unique geometry in both directions. Retain all emitted rivals, including unmapped types. Rank recurring leaders for inspection only. A repeated model output can still be wrong.
4. **Independent views.** Suggestions require unanimous accepted matches and normal family checks. When the only problem is a short support span, try a later final view and recheck the original count, 200 ms separation and 500 ms span. Keep every automatic decision and its reason.
5. **Short tracks and possible continuations.** Distinguish too few observations, short duration and insufficient spacing. Count tracks that would qualify with tentative observations. Flag unique motion-consistent pairs near a short gap for manual inspection. Keep the IDs separate and never transfer a class.

### How to interpret a recording result

**Combined FPS** divides the source frame count by elapsed time for the two worker stages in that profile, including startup, verification and per-track output. It excludes preview publication, catalog writes, final comparison packaging and official exports. **Tracking FPS** covers decoding, detection, annotation, tracking and frame validation. **UVH-26** time measures scoring, planning and track decisions after model loading. The live comparisons below use a different clock and count line crossings.

The automatic class table includes all motor tracks, including short fragments. The final row shows what would happen **if a human approved every suggestion**. Temporal ranks and fragment links are separate inspection aids. Do not add them to the number of proposed classifications. The two demos overlap and provide regression checks on one scene. Independent labels are required to measure accuracy.

**Download comparison evidence** delivers a local ZIP with the summary, a paired CSV for each source and separate production and candidate JSON files for tracking, scoring and observations. Use the two `tracks.json` files to compare original and retained votes. The job folder under `output/vision/profile-comparisons/<job>/` also holds worker logs. An interrupted or invalid job has no completed result or downloadable evidence.

## Sources and isolation

* **Demos** use the existing files `output/vision/road-traffic-demo/road-traffic-demo-first-90-seconds.mp4` and `road-traffic-demo-first-180-seconds.mp4`. These local clips are not bundled with a clean checkout. The short file is the beginning of the longer one. Report them separately.
* **Studio sources** require a completed, drained local file run with retained MP4 input, a matching UVH-26 v3, v4 or v5 receipt, a duration between 3 and 600 seconds and at most 36,000 processed frames. The dashboard accepts source identifiers only. The worker validates source hashes and frame counts. A matching saved recording is also rescored for a demo by input SHA-256, preferring v5, then v4.
* The owner API runs one comparison at a time. The guest port cannot start, inspect or download a comparison. Processing and capture starts conflict with an active comparison. Each replay has its own test journal and session. No camera starts. No production profile, track, study, official export or recording receipt is updated.
* All live runs use a fixed horizontal test line from (0.03, 0.66) to (0.97, 0.66) with the bottom centre of the vehicle as anchor. Only the demos use the median from (0.5, 0.38) to (0.5, 1). These settings are for repeatability. Check whether the line fits the scene before interpreting results on another video.

## Evidence review with the standard tracker

In **Comparison profile**, choose **Evidence review · standard tracker** before starting. The default comparison still uses the experimental tracker. Neither choice changes the normal **Process recording** or live camera configuration. The two timed sessions run independently. On 90 s, production runs first. On 180 s, the candidate runs first.

This profile uses the production detector, standard tracker, updated UVH-26 matcher, 10 Hz classification and the same preview settings. It leaves the extra motorcycle pass off. All suggestions are provisional. The profile is available only in the local owner's simulated comparison.

1. **Truck votes.** At track closure, examine an unresolved heavy-versus-medium conflict on a consistent truck or bus track. A Truck detection must have score ≥0.90 and overlap ≥0.75. Three independent supporting views must span at least 500 ms. Evidence outside those two families or a competing non-heavy score ≥0.90 blocks the suggestion. A truncated live history cannot produce a suggestion. The original votes remain in the evidence.
2. **Recording eligibility.** All tracks stay in the totals. The dashboard and CSV distinguish tracks with fewer than three confirmed observations, those with enough observations but less than 500 ms of visibility, and those unable to supply three views separated by at least 200 ms. Each track enters only one group. The report shows how many eligible tracks remain unresolved in each profile.
3. **Recording recovery.** On a matching sealed recording, select only timing-eligible tracks still unresolved by the revised first pass. Prioritize useful spacing, near-threshold decisions and clear boxes. Each plan uses at most three further views per track and no more recovery frames than production, capped at 128. The comparison scores each frame in the union once. Shared elapsed time includes comparison work and cannot establish either plan's standalone throughput.
4. **Temporal support.** For an otherwise eligible recording with unanimous votes and a short span, replace the final supporting view with a later same-class observation. Keep the original number of votes, spacing constraints, agreement threshold and vehicle-family safeguards. Standard live voting already supports a related extension.

**Track continuations.** After playback, the comparison also checks whether a heavy crossing was split across two IDs. A proposal requires unique motion and geometric continuity, no competing vehicle, a short gap, original truck evidence and an independently qualified heavy successor without a crossing. The comparison keeps both IDs and never counts a second crossing. The duration of this check is reported separately.

### Frame selection and safeguards in evidence review v2

**Simulated camera.** Production keeps the latest frame. Only the optional review worker can queue two decoded frames. If both slots fill, the oldest waiting frame is replaced. The extra slot can absorb brief delays at the cost of additional latency. Compare processed FPS, replaced frames, coverage gaps, classifier drops and both 95th-percentile delays. The server delay runs from decoding to receipt of the observation. Classifier delay starts at the first admission to the sampler and includes any wait for a better observation.

**One inference per 100 ms interval.** The review worker usually takes the first eligible frame. If a confirmed heavy vehicle was visible in the preceding 80 ms and disappears within the first 20 ms of a new interval, it holds that frame for up to 75 ms of wall time. It may select the next frame in the same interval if the vehicle returns, every existing motor vehicle remains visible and the original heavy vehicles remain heavy. Otherwise the first frame is retained, subject to the normal queue and overload limits. The selected frame supplies the pixels, boxes and actual timestamp together. Voting thresholds and clock separation are unchanged.

**Recording recovery.** The planner checks how many independent observations fit before and after each proposed timestamp. For instance, the observations at 520 and 600 ms supply only one vote. Adding a frame at 360 ms allows votes at 360 and 600 ms, even though the 520 ms observation is too close to the new frame. This can restore a deciding vote without adding more frames to the budget.

**Reading the results.** The profile identifier is `revised_evidence_review_v2`. Results from v1 remain readable. **Evidence review · proposed** shows the outcome if the proposals were accepted. **Same replay before review** isolates the effect of final review on identical frames and IDs. The independent production run can process different frames and tracks. Compare shared sample counts, unpaired crossings and original votes before attributing a change to a rule.

For saved recordings, `standalone` reports the raw plan. `alternative` preserves production decisions and includes only supported proposals on unresolved tracks. A newly assigned class based solely on omitting a competing observation is blocked. The CSV gives the reason in `guard`, with separate raw and proposed support. Check `standalone_withdrawals`, `standalone_switched` and `guards` in the summary even when the dashboard shows zero proposed withdrawals.

The evidence ZIP includes `review/review.json` and `review/crossing_support.csv` per clip for this profile. These record time, direction, original and proposed classes, selection method, supporting observations and any successor ID. The clip's `evidence_review` section in `result.json` lists the original and selected frame IDs in `selection.replacements` and the native frame overlap in `frame_comparison`. Missing overlap values mean that the sampling records could not be reconciled. Inspect `recording/tracks.csv` for both plans' native recovery timestamps and `recording/summary.json` for frame budgets and shared timing. Scores are uncalibrated. Validate suggestions independently before using them in traffic counts.

## Experimental tracker and motorcycle checks

| Area | Comparison behavior |
| --- | --- |
| 1. Experimental tracking continuity | For an established bus or truck, keep two alternate heavy-label observations through a gap of at most 200 ms. Require 12 hits, 750 ms of history, predicted overlap of at least 0.80, a unique match and no competing road vehicle during the gap. Cars cannot build that heavy-label streak. |
| 2. Production UVH-26 matching | Both current profiles reuse the decoder's query identity and box. A mapped winner must reach 0.65 and lead a competing class or unmapped type by 0.20. Preserve spatial competition, family vetoes, at least three independent votes, at least two-thirds support and the 500 ms span requirement. |
| 3. Experimental frame selection | Within the available 10 Hz sample budget, maximize independent matched views at least 200 ms apart, then favor larger, less clipped, stable, well-associated observations. Live evidence also favors the test line. Recorded classification uses the shared production sampling and recovery plan. |
| 4. Experimental motorcycle checks | An extra detector pass enlarges two overlapping road strips near the test line, at most every 200 ms. It rejects truncated, seam and duplicate boxes, retaining primary detections. If the primary pass exceeds 40 ms, defer this check until at least ten primary frames have elapsed since the last check. The additional pass runs only on simulated live feeds. |
| 5. Evidence | Compare the class at confirmation, last emitted decision support, final baseline support and alternative support. Scores are means of supporting model scores. They are uncalibrated. A score of 0.8 does not establish an 80% chance of being right. |
| 6. Local labels | Generate a blind review worksheet. Optionally score unresolved crossing tracks with an approved, calibrated local CPU model using [the local training procedure](LOCAL_CLASSIFIER.md#enable-optional-scoring-of-a-comparison). No automatic training or use of predictions as labels. |

## Reading the results

**Live** uses the standard 640-square detector with six CPU threads, 10 Hz GPU classification, a 10 Hz preview and continuity enabled on both sides. Runs are serial. The 90 s order is production then experimental, with optional previous production first. The 180 s order is reversed. The source clock keeps advancing when inference is late. The decoder replaces queued frames. Every source frame must be accounted for as processed or replaced. FPS measures processed frames per second of paced video, excluding model startup. Wall time includes worker startup and drain. P95 measures the 95th percentile of observed classification latency in milliseconds.

A gap longer than 500 ms interrupts crossing continuity. When there are gaps or very different numbers of processed frames, lower counts may mean missed traffic. If no vehicles were confirmed and no samples were available, the comparison reports missing classification evidence. A failed worker, inconsistent ledger or lost vote journal fails the replay. Check `run.log` and the corresponding replay's `worker.log`.

**Include previous production** runs a separate replay with the previous live matcher (`uvh26_live_query_aware_v2`) on the production detector, tracker and temporal selection. Current production uses `uvh26_live_query_aware_v3`. Each replay has its own frame ledger. The evidence download includes previous and current crossing pairs and timing under `previous/`. An older comparison can still display the historical **Revised matching only** row as a review opinion.

The comparison row applies the complete alternative vote to the new tracker. **Production voting on experimental tracks** retains production voting on those same comparison detections, including the extra motorcycle pass. This row shares the comparison runtime. A conservative recovery suggestion requires an unknown baseline and qualifying extra evidence. A full alternative may also withdraw or change a known label. Suggestions are never applied to saved classes.

Crossings match only when direction agrees, time differs by at most 50 ms, normalized horizontal position differs by at most 0.01 and the match is unique on both sides. Never pair IDs across independent runs. A one-sided event is unresolved evidence. It may be an actual crossing, a timing difference, a duplicate or a missed vehicle.

**Saved recording** freezes the original trajectories and scores all three voting rules using shared UVH-26 inference. The summary reports the previous policy under `previous`, revised matching under `baseline` and adaptive frame selection under `alternative`. All three share the previous recovery plan to isolate changes in matching. New Studio results carry a v5 receipt with policy `uvh26_revised_matching_v1`. The original receipt values are retained as `saved`. The elapsed time covers all three rules together. This test measures changes in classification coverage per track and cannot measure tracking improvements or separate throughput for each voting rule.

## Evidence and verification

Use **Download comparison evidence** after completion. Files are private study material. The ZIP contains the summary, crossing pairs, support CSV, available blind worksheets, optional local opinions and validated saved-track results. Keep the two denominators separate. The live rows count line crossings, while the recording rows count motor tracks. `UNSAMPLED` means that a track did not receive a final UVH estimate. `UNKNOWN` is an explicit unresolved estimate. An ineligible saved track cannot meet the view-spacing and support-span rules even with perfect matching.

* `output/vision/profile-comparisons/<job>/result.json` includes the source hash, sessions, runtime, replaced frames, gaps, per-class counts, query-only result, matching changes and local-model status.
* `output/vision/live-replays/<session>/` holds the test journal, observations, events and worker log. The comparison session also includes `uvh-review.ndjson` with decision, baseline and candidate support.
* A separate fixed-detection check can isolate bus/truck association from frame replacement. Run the following in the project root with a complete continuity session. Use the divider shown only for these demos.

```powershell
$py = '.\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe'
$visionArgs = @('-I', '-S', 'scripts/run-python.py', '--venv', 'vision-openvino/.venv', '--')
& $py @visionArgs vision/compare_live_tracking.py output/vision/live-replays/<session> --compare-heavy --divider 0.5 0.38 0.5 1
```

Replayed detections have already been rounded and filtered. Verify every changed crossing in the original video. Before promotion, obtain independent labels on held-out cameras and videos, including motorcycles, stable known classes and difficult unknowns. Compare matched crossings, duplicate and missed events, ID switches, per-class precision and recall, error among assigned classes, throughput and latency. Keep overlapping clips in the same data split. A smaller unknown count alone cannot establish accuracy.
