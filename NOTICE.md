# Notices

The application adapters and dashboard in this project are provided under GNU AGPL-3.0-only. The license text is in LICENSE. Third-party components retain their own licenses and notices.

This project uses OpenTrafficCam OTVision v0.7.2, distributed under GPL-3.0-only, including its YOLO detection wrapper and frame-based IoU tracker. The pinned source and upstream copyright/license notices are in third_party/OTVision.

This project uses Ultralytics 8.3.159 and the official COCO-pretrained YOLOv8n checkpoint under the AGPL-3.0 option. No Enterprise license is used. Official weights are downloaded locally rather than committed; their origin and checksum are in models/model-manifest.json. Upstream licensing: https://docs.ultralytics.com/models/yolov8/ and https://docs.ultralytics.com/help/contributing/.

The local recording classifier uses the Majority Voting UVH-26 RT-DETRv2-S checkpoint from AIM at the Indian Institute of Science, released under Apache-2.0. Its pinned model assets and upstream RT-DETRv2 source are downloaded locally. [Model card and license](https://huggingface.co/iisc-aim/UVH-26) · [UVH-26 technical report](https://arxiv.org/abs/2511.02563) · [RT-DETR upstream](https://github.com/lyuwenyu/RT-DETR)

The optional zero-shot recording classifier uses the SigLIP 2 base patch16-256 checkpoint from Google, released under Apache-2.0. Its pinned model files are downloaded locally. [Model card and license](https://huggingface.co/google/siglip2-base-patch16-256)

Other components, including OTAnalytics, PyTorch, React, HLS.js, FastAPI, PostgreSQL, MediaMTX, and FFmpeg, retain their upstream licenses. THIRD_PARTY_LICENSES.md records the current inventory and remaining transitive inventory work.
