# CPU-only 30 FPS feasibility — 2026-11-09

**Assessment result:** unchanged YOLOv8m/640/FP32 reached **6.92 worker FPS** in the matched offline comparison. A nano-model candidate reached **28.35 FPS over 31.74 seconds**, with full one-second bins from **25 to 30 FPS**. Neither establishes consistent live 30 FPS. The selected accuracy-first medium configuration remains unchanged.

Dare’s consequential choice remains pending: does “around 30 FPS” mean newly completed analyses, or smooth video with slower analysis? Any model/resolution/precision change or decoupled-preview behavior requires that decision. No trade-off is selected in this report.

## Scope, environment and evidence boundaries

Root executed serial CPU benchmarks on an Intel Core i5-13400F (10 physical cores, 16 logical processors), approximately 32 GiB RAM. Windows High performance was already active. Selected settings remain OpenVINO CPU, six P-core threads, one stream, FP32, 640 input, OpenCV one thread and pipelined JPEG output. API and camera remain stopped. No installs, model downloads, paid retrieval, DB actions, external messages, service starts or deployment were performed by the team.

The worker path is capture/relay → decode/latest-frame selection → detector → ordered tracker/annotation → bounded JPEG publisher → JSON/stdout → API → persistence/browser. The benchmarks use predecoded, in-memory, unpaced or explicitly paced 800×600 footage recorded at 20 FPS. They include detector, tracker, annotation, JPEG and JSON serialization to a no-op sink. **Live capture/decode, actual pipe I/O/backpressure, API, database and browser delivery are excluded.** Accuracy and controlled thermal/competing-load conditions are not measured.

Fresh source hashes are in `output/vision/fps30-2026-11-09/baseline.json`. The repository has no resolvable HEAD, so local hashes identify inspected files. Final result files record model/fixture hashes, exact invocation, installed package versions/platform, requested/effective settings, script hash, counts, source indices and timing exclusions.

## Checked results

All paths below are relative to `output/vision/fps30-2026-11-09/`.

| Configuration / result | Scope and samples | Throughput | Full 1-second completion bins | p95 completion gap |
| --- | --- | --- | --- | --- |
| Medium, 6 P-cores — `medium-matched40.json` | Worker; 40 / 5.778 s | **6.923 FPS** | 6–7 | 157.18 ms |
| Small, 6 P-cores — `small-matched40.json` | Worker; 40 / 2.435 s | **16.424 FPS** | 16, 16 | 74.33 ms |
| Nano, 6 P-cores — `nano-matched40.json` | Worker; 40 / 1.030 s | **38.840 FPS** | 38 (one full bin) | 27.29 ms |
| Medium, async throughput hint — `medium-async16-corrected.json` | Constant-input graph kernel; 120 calls | **9.203 FPS** | See raw result | See raw result |
| Nano, requested 30 Hz starts — `nano-paced30-900.json` | Worker; 900 / 31.741 s | **28.355 FPS** | **25–30**, median 29; 31 bins | **43.81 ms** |

The matched40 tests use eight warmups and the same measured source indices 8–47 without cycling. Nano’s one-second burst is not sustained evidence. Its paced follow-up uses 20 warmups and repeats a 60-frame fixture 15 times; all 900 requested/completed frames, detection arrays, JPEG hashes and completion offsets reconcile. Source scene timestamps advance at 20 Hz even when processing starts are limited to 30 Hz. Actual start timestamps are not recorded. This is processing-capacity evidence, not 900 independent scenes or fresh camera observations.

The paced run’s maximum completion gap is 62.51 ms. Full fixed bins exclude the final partial 0.741-second window, while total throughput includes that time and publisher drain. Fixed bins are not worst-case rolling windows. “Around 30” has no agreed tolerance/duration/tail rule yet, so the report does not invent one.

A separate corrected same-medium scheduling comparison gave 6.855 FPS with six P-cores, 4.955 with four, and 6.132 with ten any-core threads (`medium-6p-corrected.json`, `medium-4p.json`, `medium-10any.json`). These short runs retain the same graph/quality settings; uncontrolled load and thermals prevent attributing the entire difference to thread count. Six P-cores remains the strongest measured worker setting here.

The async graph requested 16 threads and compiled with **15 effective threads, five streams and five requests**. Its constant-input raw-output check has zero maximum absolute delta against the synchronous reference, for the first output only. Reference worker properties are separately named. This checks one graph output; it does not establish detector/tracker/JPEG equivalence or a live async implementation. Thirty completed analyses/second requires 33.3 ms average completion intervals; concurrent execution may still have much longer individual latency.

## What the comparison means for accuracy and preview

The medium model remains the accuracy-first baseline. Historical selected-target evidence in `docs/MODEL_ACCURACY_IMPROVEMENTS.md` localized/correctly labelled 15/15 reviewed passenger-car appearances with medium; nano localized 14/15 and correctly labelled 13/14 localized targets. These selected repeated appearances are a bounded regression set, not representative Al Ain precision/recall. Three reviewed small pedestrians remained unmatched with every candidate. Fresh throughput fixtures have no ground-truth quality assessment.

The annotated browser currently polls at an 80 ms minimum interval, about 12.5 fetches/second before request time and backoff (`frontend/src/AnalysisPanel.tsx:11`). It counts distinct session/frame images loaded, not browser presentation. A separate optional raw preview counts playback separately. Thus faster detection alone cannot establish 30 annotated browser updates through the current consumer.

Current boxes are baked onto their own analyzed pixels. A smooth newer video with slower reused detections needs explicit timestamp correspondence and annotation age. Backend `frame_age_ms` is time since API receipt; worker timestamps begin after decode. Neither proves sensor-to-screen freshness. Existing UI already distinguishes encoded output, annotated image updates and raw playback; source review alone does not verify rendering.

| Choice for Dare | Evidence / benefit | Main limit and next check |
| --- | --- | --- |
| Preserve medium accuracy and pursue smooth preview | Keeps selected detector; raw playback and analysis can have separate rates | Smoothness is not 30 new analyses; choose preview semantics, then demonstrate real playback and overlay age |
| Pursue approximately 30 analyses using nano | Measured 28.35 FPS over ~32 s, versus medium ~6.9 | Model quality trade-off, 25–30 FPS bins and no live evidence; requires agreed quality/tail criteria and representative labeled evaluation |
| Continue unchanged-medium CPU tuning | Existing 6 P-core setting already strongest worker result; async kernel ~9.2 FPS | No measured route to 30 with preserved settings; no promise that more tuning closes the gap |
| Investigate precision/input-shape alternatives | Official tools support experiments | No representative calibration/validation evidence here; accuracy impact and CPU benefit must be measured before selection |

No hardware purchase or GPU/CUDA route is proposed. No model, resolution, precision or preview change is implemented by this feasibility task.

## Independent checks, corrections and provenance

QA independently verified final arithmetic, completion-window counts, result counts, source indices, timestamps and script/model/fixture signatures. Reviewer independently inspected the final script and available matched/async artifacts and reported no new supported actionable source defect. Neither reran inference. All 11 baseline source hashes matched during the independent checks.

Two benchmark findings were corrected and checked:
- Initial synthetic 30 Hz timestamps conflicted with the 20 Hz fixture and affected tracker timing. Final code retains decoded PTS with source-rate fallback and explicit cycle offsets.
- Shared worker source indices misdescribed constant-input async inference. Final async reports source zero only, one used frame, no worker pipelining, and separates reference runtime from actual compiled graph properties.

Executed versions are preserved: `bench_cpu-initial.before.py` for the original diagnostic, `bench_cpu-matrix.before.py` (SHA `2465c2d850afa39889a1ddd7ce381d08e792610d51e0217cdb37c151513d7ca8`) for the first corrected matrix, and final `bench_cpu.py` (SHA `e9eb9dfd871cbaa4a1807248fb4d002e434b10802a11c0e6b3c2083aac97f199`). Initial `medium-baseline-6p.json` is diagnostic-only and is not used for quality comparison.

Historical 211 ms medium latency, earlier six-P-core 153/181 ms median/p95, later 207.55/305.17 ms, and historical nano ~27 live FPS belong to different dated workloads/settings. They are not fresh evidence for today’s selected medium live rate.

## Remaining acceptance and implementation work

| Criterion | Evidence state |
| --- | --- |
| Reproducible offline CPU feasibility comparison | Supported within stated fixture/scope; independently checked |
| All 18 requested personal roles contribute | Complete at bounded advisory/coordination level; details in `team-status.json` |
| Consistent live 30 analyzed FPS | Not demonstrated; target meaning/tolerance undecided and camera stopped |
| Smooth 30 FPS preview | Not tested |
| Representative quality equivalence | Not measured |
| Product change with working demo and passing relevant tests | No product change was made; application tests and live demo were not executed for this task |
| 30 FPS persistence capacity | Not tested; historical 300-object writer capacity was 12.2 frames/s |

Preserve finite SQLite outbox/replay, lifecycle and chronological ordering. Existing RAM-ingress metadata can be lost in a hard crash before durable commit; strict no-loss is not claimed (`docs/POSTGRES_TRACKING.md:27`). Any later async product work needs owned requests/tensors and chronological tracking/publication because the API rejects non-increasing frame IDs.

Dare owns the next decision: select analysis versus preview meaning, then agree what “consistently around 30” permits and which quality trade-offs are acceptable. Until then, the tested default stays medium FP32 and capture remains stopped.

## Sources and capability use

Checked 2026-11-09: OpenVINO [performance hints](https://docs.openvino.ai/2026/openvino-workflow/running-inference/optimize-inference/high-level-performance-hints.html) distinguish blocking latency from concurrent throughput; [streams guidance](https://docs.openvino.ai/2026/openvino-workflow/running-inference/optimize-inference/optimizing-throughput/advanced_throughput_options.html) explains latency/memory costs. [CPU precision guidance](https://docs.openvino.ai/2026/openvino-workflow/running-inference/inference-devices-and-modes/cpu-device.html) means FP32 storage alone is insufficient; this adapter requests and checks f32, below an operation-level precision audit. [Accuracy-controlled quantization](https://docs.openvino.ai/2026/openvino-workflow/model-optimization-guide/quantizing-models-post-training/quantizing-with-accuracy-control.html) requires calibration, validation and an accuracy metric. [Ultralytics’ YOLOv8 table](https://docs.ultralytics.com/models/yolov8/) provides published COCO/ONNX comparisons, not this machine’s OpenVINO or traffic accuracy.

Built-in web was used for official research. Firecrawl tools were available but not invoked; their connection was not verified and no paid call ran. Other app integrations were not needed. All 18 canonical personal definitions were discovered; every specialist completed a bounded pass. UI/UX used source inspection, Unit Tester inspected tests without executing them, DBA performed no DB operations, Security found no confirmed issue in its permitted management artifacts, and QA/Reviewer assessed actual result artifacts. The status JSON records each role’s contribution and limits.

