# Evaluate HSR classification and repeated crossings

Use the optional `hsr_precision` camera profile for [HSR survey](HSR_SURVEY.md) comparisons. Production keeps the standard detector, tracker, and UVH-26 schedule. The trial keeps that geometry and adds targeted views for unresolved vehicles. It also marks repeat passages for review. The name identifies an experiment. Measuring precision requires [independent passage labels](FIELD_SCORING.md).

## Configure a separate trial

Set `"scene_profile": "hsr_precision"` on the selected camera in a separate field home's `cameras.json`. Omit that property for the production comparison. Use OpenVINO, UVH-26 batch one and crossing review disabled. The regular three detector requests and parallel image preparation work with this option. Each camera accepts a single scene profile. A profile change starts a new interval and invalidates incompatible checkpoints.

Run the field unit tests from the repository root in PowerShell. These use synthetic observations and local temporary storage.

```powershell
$py = ".\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe"
& $py -I -S scripts/run-python.py --venv vision-openvino/.venv -- -m unittest discover -s vision -p "test_field*.py"
```

For a paired GPU replay on Windows, use the desktop test environment with the original road demos and prepared `output/hsr-mixed-upgrade/originals` fixtures. The command creates isolated production and comparison runs under `output/field-pilots`. See [workstation setup](WINDOWS_WORKSTATION.md).

```powershell
& $py -I -S scripts/run-python.py --venv backend/.venv -- scripts/desktop-classification-check.py --profile hsr_precision
```

Check `classification-comparison.json` and the per-camera evidence files. The 90-second and 180-second clips overlap, so report them separately. Compare segments with identical video hashes and survey lines. The replay checks frame counts, track IDs and geometry, event times and directions, movement pairs, and preservation of known production classes.

## How the worker prioritizes evidence

1. Track every decoded frame and keep the regular 10 Hz full-frame UVH schedule. At most one extra native crop can run in each 250 ms interval, the same limit as [dense recovery](DENSE_RECOVERY.md). The worker applies earlier votes in media order before choosing a crop. Waiting for votes and processing extra views can increase queue delay.
2. Select confirmed, observed motor vehicles whose boxes occupy at most 20% of each source dimension and sit at least 1% inside the frame. Skip vehicles with a known class or a prior veto. When all candidates are ineligible, skip that crop interval.
3. Compare nine regions covering about 62.5% of each source dimension. First maximize unresolved vehicles close to a finite counting line or gate, or with a prior passage on that identity. The proximity test uses the bottom center within a normalized distance of 0.10 and requires projection onto the segment. Break ties by the number with strong primary support, then by the number of eligible vehicles. Equal scores retain the first region, starting in the center.
4. Map detections to source coordinates. All confirmed observations compete in one-to-one matching, including those ineligible for extra votes. Clipped detections can block ambiguous assignments but cannot supply votes.
5. Require three unanimous views spanning at least 500 ms, separated by at least 200 ms. Each must have confidence of at least 0.60, intersection over union of at least 0.50, and direct overlap. Both full-frame and supplemental evidence are required. After two crop-only views the worker reserves the final slot for a full-frame observation. A conflicting or unmapped match, a family conflict or a prior production class vetoes recovery. A later primary decision can replace or withdraw a recovery.

## Review the result

The per-segment policy ID is `uvh26_hsr_precision_v1`. Each row of the camera evidence contains a `result` object.

| Result field | Interpretation |
| --- | --- |
| `telemetry.coverage_samples` | Extra UVH calls during the segment. Subtract from `uvh_samples` to check the ordinary schedule. |
| `telemetry.dense_crop_targets` | Eligible vehicle appearances in selected crops. A vehicle may appear in several crops. |
| `telemetry.precision_gate_targets` | Target appearances near the counting line or a movement gate. |
| `telemetry.precision_priority_targets` | Target appearances near a line or gate or already associated with a passage. Each appearance counts once. |
| `telemetry.precision_repeats` | Number of subsequent crossings of the counting line by the same track in this segment, including repeats of crossings in earlier contiguous segments. |
| `crossing_review_flags` | Track ID, crossing index and elapsed microseconds for each such passage. Combine with the camera and session ID to review the exact event. |
| `tracks_detail[].reason` | A final `corroborated_field_views` decision identifies an extra-view recovery. Resolve earlier events against the latest row for that session and track. |

## Inspect return trips

Open a closed shift in desktop Review Studio and select **Repeat crossings**. Check each event's video, time and direction to distinguish a genuine return trip from an extra count. The field review queue and `review_queue.csv` include the same tracks with `repeat_crossing` set to 1. This flag comes from a crossing index greater than one in that session and track. It also works on earlier recordings and production shifts without the trial profile.

Changing a vehicle class in review applies to the whole track. All passages stay in `events.csv`. Use the independent scoring workflow for duplicate adjudication. These flags cannot identify a duplicate assigned a new track ID, and the profile does not stitch broken tracks or infer movement across gaps. Reviewers should also inspect missed passages and unresolved short tracks. Neither fewer unknowns nor agreement with production establishes accuracy. Report worker FPS separately from recording FPS and queue drain time.
