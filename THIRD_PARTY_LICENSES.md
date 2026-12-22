# Third-party software and data notes

This project is being prepared as an open-source system with no paid software subscriptions or one-time software licenses.

This inventory includes historical development-PC installations. Downloaded
executables, weights, toolchains and virtual environments are not distributed in
the source repository; see [source checkout boundaries](docs/SOURCE_CHECKOUT.md).
The current selected detector is YOLOv8n on OpenVINO CPU, as recorded in
`models/active-model.json`; historical medium/GPU descriptions below are retained
for provenance and do not select an active runtime.

The optional field-camera `overhead` comparison uses the [EdgeFirst VisDrone YOLOv8n detector](https://huggingface.co/EdgeFirst/visdrone-yolov8-det) (AGPL-3.0 on the model card). The setup task fetches only [the 640 FP32 ONNX file](https://huggingface.co/EdgeFirst/visdrone-yolov8-det/blob/fe0657ddd8a2f678e5596e15efb9189aac198d1b/640/onnx/visdrone-yolov8n-det-fp32-640.onnx) from revision `fe0657ddd8a2f678e5596e15efb9189aac198d1b`. SHA-256 is `9fcba665e90280a903e96decf7d527a48e550519c40817d4eb3923f86f53ca87`. The weights and VisDrone dataset are excluded from the source checkout. Check upstream terms for your deployment.

- **OpenTrafficCam OTVision v0.7.2**: GPL-3.0-only; source is pinned in `third_party/OTVision`.
- **OpenTrafficCam OTAnalytics v0.7.5**: GPL-3.0-only; Windows release source and license are in `third_party/OTAnalytics`.
- **OTVision CPU inference extra**: includes Ultralytics 8.3.159, licensed AGPL-3.0. If we distribute or host an integrated derivative, the conservative plan is to release the corresponding source under AGPL-3.0 and meet its source-offer requirements. Do not add proprietary restrictions to covered code.
- **MediaMTX v1.21.3**: MIT; local binary is in `third_party/MediaMTX`, verified against the upstream SHA-256 manifest. Its license is alongside the binary.
- **SciPy 1.17.1**: BSD-3-Clause; now a direct pinned dependency of both CPU vision environments for global assignment in the application's motion tracker. It was already installed transitively. Retain the installed distribution's license and bundled third-party notices when distributing it. The new tracker code remains under the application's AGPL-3.0-only license.
- **PostgreSQL 18.6**: PostgreSQL License; binaries are in `.toolchain/postgresql` and its cluster is stored in `data/postgres`.
- **Python/Node packages**: dependency locks are local to the backend and frontend, but a complete transitive license inventory is not yet generated. Review a software bill of materials before public release.
- **Model weights**: the official YOLOv8n COCO-pretrained checkpoint is downloaded locally under the AGPL-3.0 option. Its pinned source and SHA-256 are in models/model-manifest.json; weights are excluded from Git. The application adapter is AGPL-3.0-only, with LICENSE and NOTICE.md. Training/field footage and any future fine-tuned weights require their own provenance.
- **Accuracy comparison checkpoints**: official YOLOv8s, YOLOv8m and YOLO11x COCO checkpoints and local FP32 ONNX exports use the AGPL-3.0 option. Their sources and hashes are in the separate `models/model-manifest-*.json` files. YOLOv8m at 640 is selected; higher-resolution and alternative exports remain comparison artifacts. No paid license, service, CUDA runtime or dependency upgrade was added for this batch. Public YouTube clips remain separate local test input, with no redistribution license inferred.
- **Optional NVIDIA GPU runtime**: the separate `vision-gpu` environment uses ONNX Runtime GPU 1.22.0 with CUDA 12.9 runtime libraries and cuDNN 9.27.0.42; CPU PyTorch 2.7.1+cpu remains in use. These NVIDIA binaries are available at no charge, but are proprietary and governed by NVIDIA license terms, not AGPL or the project license. The ordinary CPU environment remains independent and does not require these GPU runtime packages. See [GPU_RUNTIME_LICENSES.md](docs/GPU_RUNTIME_LICENSES.md) for exact pins, hashes, provenance, and distribution notes.

This file is an engineering inventory, not legal advice. Re-check upstream license files and the exact pinned dependency set before redistribution.


- **Live CPU runtime**: ONNX 1.17.0 (Apache-2.0) and ONNX Runtime 1.22.0 (MIT) are pinned with transitive dependencies in vision/uv.lock. The local ONNX export derives from the AGPL YOLOv8n checkpoint; its source and export hashes remain in models/model-manifest.json. This does not change the model license.
- **Active optimized CPU runtime**: OpenVINO 2026.4.1 (Apache-2.0) and openvino-telemetry 2025.2.0 are locked in `vision-openvino/uv.lock`, alongside CPU PyTorch, CPU ONNX Runtime and the existing OTVision stack. The application uses OpenVINO's direct Core API on the local ONNX file, explicitly targeting CPU. This environment has no NVIDIA CUDA/cuDNN runtime dependencies. The optional GPU environment above is currently inactive. OpenVINO does not change the GPL/AGPL obligations of OTVision, Ultralytics, or the model. See [CPU optimization notes](docs/CPU_OPTIMIZATION.md) and the installed wheel's license/third-party notices before redistribution.
