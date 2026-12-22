# Live profile comparison and vehicle review

When live UVH-26 estimates are enabled, the default `standard` profile uses revised matching (`uvh26_live_query_aware_v3`) with the existing detector, tracker and voting rules. The extra motorcycle detector pass and experimental bus and truck tracker run only in an [isolated replay](VEHICLE_COMPARISON.md). The camera profiles below control detector and review settings separately. Review suggestions never replace a UVH estimate or enter accepted counts.

| ANALYSIS_LIVE_PROFILE | Detector | CPU scheduling | Second opinions |
|---|---|---|---|
| standard | Configured | Configured | Off |
| review | Existing 640 square | Configured | On |
| performance | Existing 640 square | 5 performance-core threads | On |
| rectangular | 640 wide × 384 high | 5 performance-core threads | On |

## Use in VS Code

1. Use the repository's OpenVINO CPU environment and UVH-26 CUDA environment. The candidate profiles require serial motion tracking, 640 input width and no active speed or approved study calibration. Keep `ANALYSIS_INFERENCE_REQUESTS=1`. An Intel hybrid CPU supporting performance-core selection is needed to reproduce the measured scheduling experiment.
2. Run **Build Rectangular Live Detector** if the candidate asset is absent. This verifies the original local YOLOv8n checkpoint, exports static FP32 ONNX with the repository toolchain and checks the shape. A different existing candidate is preserved. The original detector is untouched.
3. Run **Compare Production and Rectangular Live Analysis (90s + 180s)** with the GPU free. This uses the two repository demo files and a separate test database per session. The order alternates between durations. Results are under `output/vision/comparisons`. Source-time matching requires the same direction, a unique pairing within 50 ms and x within 1% of the frame. Ambiguous events remain unpaired.
4. To evaluate with a real camera, stop the dashboard, set the desired `ANALYSIS_LIVE_PROFILE` value in the local `.env`, restart **Start Al Ain Dashboard** and enable **Live class estimates (UVH-26)**. Keep the UVH rate at 10 Hz. Review the runtime dimensions, verify the line and divider for the camera and stop cleanly before exporting the session. Restore `standard` and restart to return to the original profile. These settings do not change previously sealed runs or the recorded-video model.

The dashboard shows model dimensions in width × height order. The worker uses normalized source coordinates. The rectangular detector fits a 16:9 feed with less padding. Recheck other aspect ratios and border cases before use at a different site.

## Review logic and exports

The production classifier keeps its original votes. For the optional comparison a UVH decoder query is one vehicle proposal. If alternative labels compete on the same query, a mapped winner must score at least 0.65 and lead all other classes and unmapped alternatives by at least 0.20. Separate proposals still compete spatially. A second track history starts only at a changed match, reusing the existing GPU inference. Recovery suggestions require an original unknown, newly recovered evidence, valid temporal agreement and no vehicle-family veto. An accepted label that the comparison would change is flagged separately.

The live process writes final, per-track metadata under `output/vision/live-review/<session>/uvh-review.ndjson`. Retain this local file with its sealed session. A normal dashboard export includes a ranked `review_queue.csv` and an `event_details.csv` with separate provisional columns. Priority 1 covers conflicts, disagreements and opposite directions. Priority 2 flags other possible recoveries. Priority 3 covers the remaining unknown or nearby cases. Simulations use the detector at confirmation. For a host without that exact label the queue uses disagreements on sampled frames, named separately. A score in the export is an uncalibrated average over supporting views. It is not an accuracy probability.

A stopped or interrupted evidence stream may lack a matching epoch or a final track. If optional opinions cannot be reconciled, the dashboard exports original counts with a warning in the manifest. The CLI also supports `--without-opinions`. Files are local and may contain sensitive traffic metadata. Keep originals and derived review material under the same access and retention rules.

## Reproduce and inspect a simulation

From the repository root in PowerShell, an example for the five-thread square detector is

```powershell
$py = '.\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe'
$backendArgs = @('-I', '-S', 'scripts/run-python.py', '--venv', 'backend/.venv', '--')
& $py @backendArgs scripts/compare-live-profiles.py --run performance
```

Use `--run review` for the standard detector and CPU settings with the optional comparison enabled. To compare existing sessions or reconstruct exported events using temporary PostgreSQL, substitute the printed UUIDs for the variables below.

```powershell
& $py @backendArgs scripts/compare-live-profiles.py $reference $candidate --output "output/vision/comparisons/$candidate"
& $py @backendArgs scripts/check-live-review.py $reference $candidate
```

The second command reprocesses the saved observations through the host event pipeline, checks against sealed classes and prepares review packages under each simulation folder. Each simulation uses a test camera and independent storage. Production databases are excluded.

## Human review and training

To make a standalone offline review sheet with up to three source views per track, supply the source matching the selected session. For example, with a 180-second candidate run

```powershell
$trainingArgs = @('-I','-S','scripts/run-python.py','--venv','vision-training/.venv','--')
$folder = "output/vision/live-replays/$candidate"
$clip = 'output/vision/road-traffic-demo/road-traffic-demo-first-180-seconds.mp4'
& $py @trainingArgs scripts/build-blind-review.py --replay $folder --clip $clip --output "$folder/blind-review.html"
```

The HTML embeds image crops. Keep it private. Open it locally, use 1–5 to choose a class and arrow keys to change tracks. Export the CSV before closing. The page shows no model predictions. Use the approved physical vehicle group ID if available. Select Unknown when a track contains different vehicles or the footage is ambiguous. The optional `--queue` restricts the worksheet to the selected session's review queue. A priority-only set gives a biased accuracy estimate.

Follow [local classifier and calibration instructions](LOCAL_CLASSIFIER.md) for verified annotations, dataset provenance and training. Human worksheet rows are a selection aid and cannot authorize their own training labels. Keep overlapping recordings together, reserve independent sessions for calibration and evaluation, and annotate missed crossings separately. The secondary model runs only on selected tracks offline. A low-confidence local decision abstains. Training and calibrated accuracy remain unavailable until a suitable reviewed dataset exists.
