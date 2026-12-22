# Dense traffic classification trial

Set `"scene_profile": "dense_precision"` on a single [field camera](FIELD_CAMERAS.md) in an isolated comparison. The policy ID is `uvh26_dense_precision_v1`. Use OpenVINO and batch-one UVH-26 with crossing review turned off. Omit the profile for production. Switching profiles starts a separate tracking interval and prevents checkpoint reuse across policies.

## Why focus on crossings

Camera 05 in the earlier [HSR precision](HSR_ACCURACY.md) pilot `6cf63244-44f3-4692-9bc2-7f10d4b15084` produced 114 line crossings across 82 track identities in 747 frames. The final classes left 65 crossings unresolved across 44 identities. The figures below describe that earlier pilot. They do not measure the new trial's accuracy.

| Reason for review | Crossings | Distinct track identities |
| --- | ---: | ---: |
| Track lasted less than half a second at 25 FPS | 19 | 19 |
| Conflicting study classes on a longer track | 25 | 9 |
| Insufficient agreement | 13 | 10 |
| Insufficient independent views | 3 | 3 |
| Insufficient evidence span | 4 | 2 |
| Unmapped vehicle type | 1 | 1 |
| **Total** | **65** | **44** |

To reproduce the grouping, join each event in `cam05-evidence.ndjson` to the last track row by session and track ID. Keep final `UNKNOWN` rows. Group tracks with fewer than 13 frame intervals between their first and last confirmed observations first. Use the final classification reason for the remaining rows. For variable frame rates use actual timestamps. A repeated track can represent a return trip, a duplicate or an identity error. Inspect the video before drawing conclusions about vehicle counts.

## Changes in the trial

- The detector and tracker still process each frame in order. The baseline full-frame UVH schedule stays at 10 Hz. The worker can use at most one additional crop in each 250 ms camera-time interval.
- Restrict extra votes to observed, confirmed and unresolved motor vehicles. With a counting line or movement gates, the bottom center must be within 0.10 normalized distance of a finite segment. Without configured lines all otherwise eligible small vehicles compete. Each box must be at most 20% of each image dimension and at least 1% inside the source frame.
- Skip extra calls when no candidate could supply an independent view. A later frame in the same 250 ms interval can still use the slot once a candidate qualifies, including across a segment boundary. Two crop-only views reserve the remaining slot for full-frame evidence. An agreeing strong full-frame observation arriving too soon to be a third vote can replace the second crop. The replacement counts once and increases separation from the first observation. Weak or ambiguous observations cannot fill the slot.
- Score nine candidate crops covering approximately half of each original dimension. Prefer the region with the most eligible targets that already have strong full-frame support, then those with prior passages, then the total eligible population. Project detections back to the original image. All confirmed neighbors still compete, and crop-edge detections cannot vote.
- Require three unanimous views, including both full-frame and supplemental evidence. Keep confidence at least 0.60, overlap at least 0.50, separation at least 200 ms and overall span at least 500 ms. Family conflicts, unmapped matches, dissent and previous production decisions still block recovery. No crop can create a track, generate a crossing or reverse a known primary class.

This can reduce wasted inference, but does not guarantee higher FPS or fewer unknowns. Measure worker FPS, extra calls, queue lag and completed frames on the same source bytes. Verify matching geometry, known classes, track IDs, all crossing times, directions and movements. Compare the number of unresolved crossings and distinct unresolved identities separately. Use [the precision guide](HSR_ACCURACY.md) to interpret telemetry and review repeated passages.

## Collect independent reference evidence

1. Reserve continuous intervals from a different time or camera before tuning. Include both congested and free-flowing traffic. Do not treat overlapping 90-second and 180-second examples as independent validation.
2. Have observers enumerate every crossing in the reserved video without model overlays. Record a unique passage reference, UTC time, direction and vehicle class. Flag obscured or disputed cases for a second observer. Keep an unknown human class if the vehicle cannot be identified.
3. Freeze the reference list. Use [independent field scoring](FIELD_SCORING.md) to adjudicate primary links, duplicates, false positives and misses against each profile. Compare per-class precision and recall as well as the absolute number of unknowns.
4. Separately collect challenging examples from the review queue for diagnosis, including repeated conflicts, brief tracks and disagreements between profiles. These selected examples are useful for training or calibration once labeled, but introduce selection bias in an accuracy estimate.

## Run the isolated unit tests

```powershell
$py = ".\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe"
& $py -I -S scripts/run-python.py --venv vision-openvino/.venv -- -m unittest discover -s vision -p "test_field_dense_precision.py"
```

The tests exercise timing boundaries, competing identities, odd image dimensions, strong and rejected evidence, checkpoint restoration, profile isolation and production motion equivalence with synthetic observations. They do not require a GPU.
