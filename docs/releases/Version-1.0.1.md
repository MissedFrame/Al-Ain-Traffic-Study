# Al Ain Traffic Data Collection Version 1.0.1

Version 1.0.1 connects the recorded-video workflow from upload through tracking, Review, automatic classification, and exports. It also adds a local CPU + GPU profile for imported recordings and a separate browser-camera workflow for visitors.

## Recording workflow

1. **Recordings** imports a local H.264 or AV1 MP4 of up to 5 GB. Studio verifies the source and keeps a retained copy for playback. **Process recording** starts a new analysis with its own run and track IDs. The status panel shows accepted frames, rejected frames, and the database progress.
2. **Review** opens as soon as tracking finishes and the saved data are ready. Playback uses the original video timestamps to align boxes to the frame on screen. Selecting a track can jump to a saved observation. Review and operator decisions are available while the automatic classifier runs.
3. **Results** automatically displays the completed recording's track totals and its motor-vehicle subset. Once classification settles, it displays exploratory LV, MV, HV, MC, and UNKNOWN counts alongside any separately recorded operator decisions.
4. **Export these results** opens **Reports** with the exact Results snapshot selected. One report job produces PDF, Excel, and summary CSV, plus a track-detail CSV. The three summary formats carry the same Results SHA-256 and class totals. If the saved selection changes before generation, the report asks for a refreshed preview. Existing packages remain tied to their original snapshots.

Track counts represent persisted tracker IDs. Passage and turning counts use separately configured lines and gates. Speed measurements require a measured distance and its reference. Reports can also show results for an explicit elapsed trim. The automatic classification receipt applies to the whole recording. See the [system overview](../SYSTEM_OVERVIEW.md).

## Tracking and CPU + GPU execution

- **Detector** runs pinned YOLOv8m FP32 at 1280 × 1280. A provisioned CUDA profile uses ONNX Runtime on the NVIDIA GPU with TF32 disabled. The CUDA profile verifies the runtime and model and stops if CUDA initialization fails. An OpenVINO CPU recording profile is available for compatible installations.
- **CPU work** includes FFmpeg decoding, motion tracking, frame annotation, database writes, and postprocessing. The repaired tracker restricts confirmed-track movement relative to vehicle size, reducing links between nearby vehicles. The replay carries the original variable-rate presentation timestamps through the pipeline.
- **Automatic crops** come from original recording pixels and saved track geometry. The selector prefers visible, well-framed views across time and avoids heavy overlap and frame boundaries. TinyCLIP on CPU combines the selected views and saves one outcome per eligible motor track. Tracks with insufficient or conflicting evidence receive `UNKNOWN`. The live camera workflows keep their separate CPU configuration.

The adaptive pilot accepts up to 30 minutes and 2,000 observed motor tracks, subject to the recording and crop workload limits. If the pilot cannot produce a verified receipt, Results marks classification as unavailable while retaining the observed track totals. See the [classification tools](../LIVE_CLASSIFICATION_TOOLS.md).

## Verified local replay

The December 6, 2026 check used a 26-minute recording on the Windows development workstation with a GeForce RTX 4060 Ti. All **46,482** source timestamps matched the saved analysis, with **zero rejected frames**. Tracking took **50 minutes 7 seconds** at **15.46 accepted frames per second**. The partial CPU-only trial averaged **1.41 accepted frames per second** over its 5,988 frames. Both rates use the interval from worker readiness to the last trace write. Classification took a further **16 minutes 12 seconds** after scoring began.

| Saved result | Count |
| --- | ---: |
| Total tracks | 2,256 |
| Motor-vehicle tracks | 1,724 |
| LV, light vehicle | 2 |
| MV, medium vehicle | 145 |
| HV, heavy vehicle | 0 |
| MC, motorcycle | 1 |
| UNKNOWN | 1,576 |

Review displayed a selected track aligned to its saved playback frame before classification finished. PDF, Excel, and CSV independently matched the saved Results digest and the counts above. Both calibration vans received MV and the scooter received MC. The pilot abstained on **91.4%** of motor tracks. This same-recording calibration establishes workflow behavior. Study-class accuracy still requires independently labeled recordings representative of field conditions.

The local verification recorded **601 passing tests** across the frontend (193), vision (146), classification (162), backend recording workflow (80), and Studio launcher (20). The frontend production build passed. Two other native PostgreSQL test classes require their dedicated isolated fixture and were outside that passing total.

## Installation and visitor capture

On a prepared host, run **Tasks: Run Task → Start Al Ain Dashboard** in VS Code and open `http://127.0.0.1:8000/`. The task starts the dashboard and local services. A hash-pinned local `data/runtime/studio-dashboard.json` selects the private Studio profile. The [profile assembler](../../scripts/assemble-studio-imports.py) uses an existing verified predecessor runtime and local assets. For the repaired profile, use `--adaptive-recording --recording-pilot <directory>` and add `--cuda-recording` for CUDA after provisioning the compatible NVIDIA and ONNX Runtime packages. See the [source checkout prerequisites](../SOURCE_CHECKOUT.md).

**Browser camera invitations** gives a visitor a one-time link to record from their own browser. Only port `5180` is forwarded for visitors. The owner dashboard on `8000` and private Studio on `18086` stay local. A registered study viewpoint is required to persist visitor study tracks. See the [visitor setup and recovery guide](../REMOTE_CAMERA.md).

This is a source release. The configured runtime, databases, media, CVAT labels, model weights, credentials, and verified export packages remain in local ignored storage.
