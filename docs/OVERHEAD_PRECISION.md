# Optional overhead detection with overlapping views

Select `"scene_profile": "overhead_precision"` on one [field camera](FIELD_CAMERAS.md) in a separate trial. This setting targets a high, top-down view where vehicles are small in the full image. Leave the setting out for normal production. Use `"overhead"` as the single-pass comparison to isolate the effect of tiling with the same detector.

Use the VS Code task **Install Optional Overhead Camera Detector (VisDrone)** on every analysis computer first. Both overhead profiles use the same pinned 640-pixel FP32 VisDrone YOLOv8n weights. Missing or inconsistent weights cause an error. The worker requires OpenVINO CPU detection, batch-one UVH-26 and crossing review disabled. Each camera accepts one scene profile. Start a new tracking interval after changing profiles. A checkpoint from the other profile is incompatible.

## How the worker handles a frame

1. Detect the original full frame. Preserve its existing confidence threshold, labels, boxes and ordering.
2. For a 1920 × 1080 frame, inspect two 1080 × 1080 crops spanning columns 0–1079 and 840–1919. They overlap by 240 pixels. A 20-pixel-wide car spans roughly 12 detector pixels in a crop versus 7 in the whole-frame pass. The worker uses two vertical crops on portrait footage and four overlapping crops when the longer dimension is less than 1.5 times the shorter dimension.
3. Keep additional car, truck, bus and motorcycle proposals with confidence of at least 0.45. Exclude boxes within two detector pixels of an artificial tile edge. Restore coordinates in the full image. The original camera boundary remains valid.
4. Compare the strongest additional proposals against full-frame motor vehicles and earlier accepted proposals. Reject duplicates across labels if intersection over union reaches 0.40 or the overlap covers at least 70% of the smaller box. Keep at most 300 total boxes including the original detections.
5. Send one merged result per frame to the normal tracker in source order. All views use the existing bounded pool of one, two or three requests. A timed-out inference aborts the frame. The VisDrone labels are tracking hints. The `uvh26_field_coverage_v1` policy still requires UVH evidence for survey classification, so additional tracks can remain unknown.

## Check the trial

Run the CPU-only geometry, merge, worker and checkpoint tests from the project root.

```powershell
$py = ".\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe"
$vision = @("-I", "-S", "scripts/run-python.py", "--venv", "vision-openvino/.venv", "--")
& $py @vision -m unittest discover -s vision -p "test*overhead*.py" -v
```

For the ten saved, distinct Full HD fixtures, run the simulation on an idle analysis machine with its UVH GPU available. The following command assigns the new profile only to cam08.

```powershell
$backend = @("-I", "-S", "scripts/run-python.py", "--venv", "backend/.venv", "--")
& $py @backend scripts/field-pilot.py --levels 10 --width 1920 --distinct-sources --seconds 12 --analysis --overhead-precision cam08
```

Inspect `result.profile.scene_profile`, `result.detector_sha256` and these segment telemetry fields in the pilot evidence.

| Telemetry | Meaning |
| --- | --- |
| `overhead_base_vehicles` | Motor vehicle boxes across the full-frame passes |
| `overhead_tile_passes` | Additional inference calls, normally twice the frame count for Full HD |
| `overhead_tile_candidates` | Tile motor vehicle proposals after clipping and confidence checks, before merging |
| `overhead_tile_added` | Additional motor vehicle boxes retained across frames after merging and the cap |

Each box can reappear on many frames. Compare crossings, duplicate tracks, unknowns, end-to-end FPS, recording continuity and queue drain on the same input and time window. Three detector passes per Full HD frame increase CPU work. Forward timing sums individual request latencies even when requests overlap. Use wall time to assess throughput.

### Spot check on the saved cam08 source

A CPU OpenVINO check on four frames from the local 1920 × 1080 cam08 intersection clip compared the original overhead detector and the tiled profile. The sampled zero-based frame indices were 0, 150, 350 and 610. The original 160 boxes, including 155 motor vehicle boxes, remained in the merged output. Eight tile passes supplied 209 proposals after filtering. The merge retained 24 additional boxes, distributed as 8, 6, 6 and 4 across the four frames.

The view includes parked vehicles, vehicles at the image edges and changing camera zoom. Extra boxes can describe any of those, including the same vehicle on multiple frames. Review moving vehicles at the actual crossing lines and confirm that the camera stays fixed during a survey. An independent hand count is needed before drawing conclusions about recall or count accuracy.
