# Optional UVH-26 recovery for crowded camera views

Use `"scene_profile": "dense_recovery"` on an individual [field camera](FIELD_CAMERAS.md) to try additional close views of small vehicles. Omit the property for production. Select just one profile per camera. The separate `dense` option also changes the motion tracker. This option keeps the production detector and tracker.

Run the comparison with OpenVINO and UVH-26 batch one, with crossing review off. No additional model is required. Configure a separate trial before collecting evidence. A policy change starts a new camera interval and prevents reuse of an incompatible checkpoint.

## What the worker does

1. Keep the normal 10 Hz full-frame UVH-26 sampling schedule. Tracking continues on every decoded frame.
2. Reserve at most one additional UVH sample per 250 ms of camera time, using only frames absent from the regular schedule. Skip it when there are no observed, confirmed motor vehicles with boxes at most 20% of the source width and height and at least 1% from the image boundary.
3. Score nine possible regions of the original main-stream image. Each covers about 62.5% of each dimension, giving approximately 1.6 times the linear detail at the classifier input. Each fully enclosed eligible vehicle earns one point. A vehicle within 10% normalized distance of a counting line or movement gate earns two more. Select one region, with a central preference on ties. The selection uses geometry so processing delays cannot alter it.
4. Map the new UVH detections back into original coordinates. Check all confirmed observations on that frame as competing identities, including other road users. Detections near the crop boundary can make a match ambiguous but cannot provide a vote.
5. Recover only a still unresolved identity with three unanimous strong views, including both ordinary and supplemental evidence. Each view requires confidence of at least 0.60, box intersection over union of at least 0.50, and direct overlap without rider containment. Views must be at least 200 ms apart and span at least 500 ms. A conflicting or unmapped association, an incompatible vehicle family or an earlier production decision vetoes recovery. Later evidence can withdraw an estimate. A subsequent production class takes precedence.

## How to check a trial

For an isolated simulation with the [local pilot fixtures](FIELD_CAMERAS.md#run-a-test-without-cameras), run this from the project root in PowerShell. Use an idle analysis GPU.

```powershell
$py = ".\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe"
$backend = @("-I", "-S", "scripts/run-python.py", "--venv", "backend/.venv", "--")
& $py @backend scripts/field-pilot.py --levels 2 --width 1920 --seconds 12 --analysis --dense-recovery cam02
```

Check the camera evidence for `policy_id` equal to `uvh26_dense_recovery_v1`. For each sealed segment, `telemetry.coverage_samples` counts extra UVH calls. `telemetry.dense_crop_targets` counts target appearances across those crops. The same vehicle can appear more than once. Look for `reason` equal to `corroborated_field_views` in the latest track row for each session and track ID. Join earlier crossings to those latest rows because their classes can change.

Compare the exact same sealed video bytes and camera geometry under both profiles before attributing a difference to the profile. Check track IDs, frame ranges, crossing times and directions, movement pairs, all previously known classes, unresolved counts and processing time. Live replays can begin and end on different frames. Compare only aligned evidence. Extra inference can increase queue delay.

The earlier camera 5 pilot on 566 frames illustrates a limit. Its 50 unresolved crossings involved 38 track IDs. Sixteen of those IDs lasted less than half a second at 25 FPS and accounted for 16 crossings. Another seven had conflicting classes and accounted for 14 crossings. The additional views cannot extend a track's lifetime or settle contradictory labels by lowering the evidence threshold. A smaller unresolved count alone does not establish better accuracy. Use [independent field scoring](FIELD_SCORING.md) to check accuracy before considering a production change.
