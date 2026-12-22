"""Offline inference for the AIM@IISc UVH-26 Majority Voting RT-DETRv2-S checkpoint."""

from __future__ import annotations

from collections import defaultdict
from hashlib import file_digest, sha256
from io import BytesIO
from importlib.util import module_from_spec, spec_from_loader
import math
from pathlib import Path
import sys
from typing import TYPE_CHECKING
from zipimport import zipimporter

from .uvh26_matching import _label_key, matching_policy

if TYPE_CHECKING:
    import numpy as np


MODEL_ID = "iisc-aim/UVH-26"
MODEL_REVISION = "4a22412775adb6f97f22735647afee976b4638a0"
ANNOTATION_REVISION = "59f82c57821e8a54dc40bc1f42e83909dbad0b70"
UPSTREAM_REVISION = "0e359ab8821311d31108c3956111bf261a556056"
CHECKPOINT = "UVH-26-MV-RT-DETRv2-S.pth"
CONFIG = "rtdetrv2_s.yaml"
LABELS = "uvh_classes.txt"
ASSETS = {
    CHECKPOINT: (
        f"weights/RT-DETRv2-S/{CHECKPOINT}",
        "da733d3e3934d5d0c10766ae06f33d0d8e6845902decf507b9ef22e02c854bb1",
    ),
    CONFIG: (
        f"configs/{CONFIG}",
        "a7e1ff803f67f9145059d5c01c262bdda896884751de92d71595b14a480b065f",
    ),
    LABELS: (
        LABELS,
        "25f10538d6e75845ff64caa51c28061fea4f9d90e5bb293ffebb813dc91c3ecf",
    ),
}
SOURCE_ARCHIVE = "rtdetr-source.zip"
SOURCE_ARCHIVE_HASH = "dd2cf53d8f8550d4f43e712eed384044312b14fc97050c97ddefdd5bda50806f"
SOURCE_PACKAGE = Path(f"RT-DETR-{UPSTREAM_REVISION}") / "rtdetrv2_pytorch" / "src"
ASSET_DIRECTORY = Path(".toolchain/uvh26")
_NAMESPACE = f"_traffic_uvh26_rtdetr_{UPSTREAM_REVISION}"

Box = tuple[float, float, float, float]
Detection = tuple[str, float, Box]


def _duplicate_query_indices(queries: list[int], detections: list[Detection], min_score: float,
                             class_map: dict[str, str]) -> set[int]:
    """Discard duplicates only if one query's eligible labels share a study class."""
    groups = defaultdict(list)
    for index, (query, detection) in enumerate(zip(queries, detections, strict=True)):
        if detection[1] >= min_score:
            groups[query].append(index)
    duplicate_indices = set()
    for indices in groups.values():
        if len(indices) < 2:
            continue
        classes = {class_map.get(_label_key(detections[index][0])) for index in indices}
        if len(classes) == 1 and None not in classes:
            strongest = max(indices, key=lambda index: detections[index][1])
            duplicate_indices.update(index for index in indices if index != strongest)
    return duplicate_indices


def _merge_query_detections(queries: list[int], detections: list[Detection], min_score: float,
                            class_map: dict[str, str]) -> list[Detection]:
    duplicate_indices = _duplicate_query_indices(queries, detections, min_score, class_map)
    return [detection for index, detection in enumerate(detections) if index not in duplicate_indices]


def matches_sha256(path: Path, expected: str) -> bool:
    if not path.is_file():
        return False
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest() == expected


def _upstream_config(archive: Path):
    # Give upstream's relative imports a private namespace rather than replacing a top-level src.
    if _NAMESPACE not in sys.modules:
        # Import the verified archive directly so an extracted file or stale bytecode
        # cannot change the code that is actually loaded.
        archive = archive.resolve()
        package = archive / SOURCE_PACKAGE
        importer = zipimporter(str(package.parent))
        code = importer.get_code(SOURCE_PACKAGE.name)
        spec = spec_from_loader(_NAMESPACE, loader=None, is_package=True)
        spec.submodule_search_locations.append(str(package))
        spec.origin = str(package / "__init__.py")
        module = module_from_spec(spec)
        sys.modules[_NAMESPACE] = module
        try:
            exec(code, module.__dict__)
        except Exception:
            for name in tuple(sys.modules):
                if name == _NAMESPACE or name.startswith(f"{_NAMESPACE}."):
                    del sys.modules[name]
            raise
    return sys.modules[f"{_NAMESPACE}.core"].YAMLConfig


CHECKPOINT_BYTES = 322_689_901  # Pinned MV RT-DETRv2-S checkpoint.


def _verified_checkpoint(path: Path, expected: str) -> BytesIO:
    """Read the pinned weights sequentially once, then serve Torch's seeks from RAM."""
    # Bound the temporary allocation for an accidentally replaced or truncated file.
    size = CHECKPOINT_BYTES
    error = f"UVH-26 asset missing or changed: {CHECKPOINT}. Run scripts/setup-uvh26.py."
    if not path.is_file() or path.stat().st_size != size:
        raise RuntimeError(error)
    with path.open("rb") as stream:
        payload = stream.read(size + 1)
    if len(payload) != size or sha256(payload).hexdigest() != expected:
        raise RuntimeError(error)
    return BytesIO(payload)


class UVH26Detector:
    def __init__(self, assets: Path, device: str):
        import torch
        import yaml
        from PIL import Image
        from torchvision.transforms import Compose, Resize, ToTensor

        self._torch = torch
        self._from_rgb = Image.fromarray
        self._device = torch.device(device)
        if self._device.type == "cuda" and not torch.cuda.is_available():
            raise RuntimeError("CUDA is unavailable in this UVH-26 environment. Use its CUDA runtime or choose cpu.")

        # The COCO loader preserves raw category IDs when remapping is disabled. The
        # published MV annotations use 1–14, leaving output index 0 unused.
        classes = (assets / LABELS).read_text(encoding="utf-8").splitlines()
        self._labels = dict(enumerate(classes, start=1))
        if len(self._labels) != 14 or len(set(classes)) != 14 or not all(classes):
            raise RuntimeError("Unexpected UVH-26 label table")

        config_path = assets / CONFIG
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        variant = config["model_variants"][config["active_model_variant"]]
        # The public config nests the variant settings. Upstream YAMLConfig reads
        # flat model sections, and the detection checkpoint already has the backbone.
        backbone = {**variant["PResNet"], "pretrained": False}
        with _verified_checkpoint(assets / CHECKPOINT, ASSETS[CHECKPOINT][1]) as stream:
            checkpoint = torch.load(stream, map_location="cpu", weights_only=True)
        state = checkpoint["ema"]["module"] if "ema" in checkpoint else checkpoint["model"]
        # The public YAML declares 16 classes, but the published MV classification
        # heads have 15 logits. Derive the exact dimensions from the verified weights.
        num_classes = state["decoder.enc_score_head.bias"].numel()
        if num_classes != max(self._labels) + 1:
            raise RuntimeError("UVH-26 classifier dimensions disagree with the published category IDs")
        config_class = _upstream_config(assets / SOURCE_ARCHIVE)
        cfg = config_class(
            str(config_path),
            num_classes=num_classes,
            PResNet=backbone,
            HybridEncoder=variant["HybridEncoder"],
            RTDETRTransformerv2=variant["RTDETRTransformerv2"],
        )
        if cfg.postprocessor.num_classes != num_classes or cfg.postprocessor.remap_mscoco_category:
            raise RuntimeError("Unexpected UVH-26 classifier dimensions or ID remapping")
        cfg.model.load_state_dict(state, strict=True)
        self._model = cfg.model.deploy().to(self._device).eval()
        self._postprocessor = cfg.postprocessor.deploy().to(self._device)
        self._resize = Resize(tuple(config["eval_spatial_size"]))
        self._transform = Compose([self._resize, ToTensor()])
        self.provenance = {
            "model": f"{MODEL_ID}/{CHECKPOINT}",
            "model_revision": MODEL_REVISION,
            "checkpoint_sha256": ASSETS[CHECKPOINT][1],
            "checkpoint_parameters": "ema.module" if "ema" in checkpoint else "model",
            "rtdetr_revision": UPSTREAM_REVISION,
            "annotation_revision": ANNOTATION_REVISION,
            "class_ids": self._labels.copy(),
            "classifier_logits": num_classes,
            "device": str(self._device),
            "gpu_name": torch.cuda.get_device_name(self._device) if self._device.type == "cuda" else None,
            "torch": str(torch.__version__),
            "cuda": torch.version.cuda if self._device.type == "cuda" else None,
            "input_size": config["eval_spatial_size"],
        }

    def predict(self, images: list[np.ndarray]) -> list[list[Detection]]:
        """Take RGB uint8 HWC frames and emit scores and clipped normalized xyxy boxes."""
        return self._predict(images, query_aware=False)

    def predict_query_aware(self, images: list[np.ndarray]) -> list[list[Detection]]:
        """Emit detections with duplicate study-class hypotheses from one query collapsed."""
        return self._predict(images, query_aware=True)

    def predict_query_evidence(self, images: list[np.ndarray]) -> list[list[tuple[int, Detection]]]:
        """Retain true decoder query identities for revised matching and comparison."""
        return self._predict(images, query_aware=True, keep_queries=True)

    def live_bgr_predictor(self, max_batch):
        """Create a single-owner predictor for the field child's bounded BGR pipe."""
        return _LiveBGR(self, max_batch)

    def _query_postprocess(self, outputs):
        from torchvision.ops import box_convert

        if not self._postprocessor.use_focal_loss:
            raise RuntimeError("UVH-26 query matching requires the focal-loss postprocessor")
        # The pinned focal-loss postprocessor selects a flattened query/class top-k.
        # Keep its query index before gathering the box in normalized coordinates.
        logits = outputs["pred_logits"]
        scores, indices = self._torch.topk(logits.sigmoid().flatten(1), self._postprocessor.num_top_queries, dim=-1)
        query_ids = indices // self._postprocessor.num_classes
        labels = indices % self._postprocessor.num_classes
        boxes = box_convert(outputs["pred_boxes"], in_fmt="cxcywh", out_fmt="xyxy")
        boxes = boxes.gather(1, query_ids.unsqueeze(-1).expand(-1, -1, boxes.shape[-1]))
        return labels, boxes, scores, query_ids

    def _predict(self, images: list[np.ndarray], *, query_aware: bool, keep_queries=False):
        if not images:
            return []
        torch = self._torch
        tensors = []
        for image in images:
            if image.dtype.name != "uint8" or image.ndim != 3 or image.shape[2] != 3 or not image.size:
                raise ValueError("UVH-26 expects nonempty RGB uint8 HWC frames")
            tensors.append(self._transform(self._from_rgb(image)))
        batch = torch.stack(tensors).to(self._device)
        with torch.inference_mode():
            outputs = self._model(batch)
            if query_aware:
                return self._detections(*self._query_postprocess(outputs), keep_queries=keep_queries)
            sizes = torch.ones((len(images), 2), dtype=torch.int64, device=self._device)
            return self._detections(*self._postprocessor(outputs, sizes))

    def _detections(self, labels, boxes, scores, query_ids=None, *, keep_queries=False):
        query_aware = query_ids is not None
        if query_aware:
            queries = query_ids.tolist()
            if not keep_queries:
                policy = matching_policy()
        labels, boxes, scores = labels.tolist(), boxes.clamp(0, 1).tolist(), scores.tolist()
        result = []
        for frame, (frame_labels, frame_boxes, frame_scores) in enumerate(zip(labels, boxes, scores, strict=True)):
            detections: list[Detection] = []
            accepted_queries = []
            rows = zip(frame_labels, frame_boxes, frame_scores, strict=True)
            for index, (label, (x1, y1, x2, y2), score) in enumerate(rows):
                if label in self._labels and math.isfinite(score) and x1 < x2 and y1 < y2:
                    detections.append((self._labels[label], score, (x1, y1, x2, y2)))
                    if query_aware:
                        accepted_queries.append(queries[frame][index])
            if keep_queries:
                result.append(list(zip(accepted_queries, detections, strict=True)))
                continue
            if query_aware:
                detections = _merge_query_detections(accepted_queries, detections, policy["min_detection_score"],
                                                     policy["class_map"])
            result.append(detections)
        return result


class _LiveBGR:
    """Keep FP32 inference and every query. Reuse one graph for the hot batch-one path."""

    def __init__(self, detector, max_batch):
        self.detector = detector
        torch = detector._torch
        self.graph = None
        # PIL resize is channel independent. Transfer BGR bytes, then reorder on
        # device. CUDA division by 255 can differ from CPU ToTensor by one ULP.
        self.host = torch.empty((max_batch, *detector.provenance["input_size"], 3),
                                dtype=torch.uint8, pin_memory=True)
        self.pixels = self.host.numpy()
        self.levels = torch.arange(256, dtype=torch.float32).div_(255).to(detector._device)
        self.completion = torch.cuda.Event(blocking=True)
        with torch.inference_mode():
            self._capture()

    def _replay(self, graph):
        # Sleep while the GPU works. A spinning stream wait can occupy a CPU
        # core needed by OpenVINO. Fence all four host copies before returning.
        graph.replay()
        self.completion.record(self.detector._torch.cuda.current_stream())
        self.completion.synchronize()

    def _forward(self, count):
        data = self.host[:count].to(self.detector._device, non_blocking=True)
        # Match the contiguous NCHW layout produced by the offline torch.stack.
        indices = data.permute(0, 3, 1, 2).flip(1).contiguous().long()
        batch = self.levels[indices]
        return self.detector._query_postprocess(self.detector._model(batch))

    def _capture(self):
        import numpy as np

        torch = self.detector._torch
        stream = torch.cuda.Stream()
        stream.wait_stream(torch.cuda.current_stream())
        self.pixels[0].fill(0)
        with torch.cuda.stream(stream):
            for _ in range(3):
                warm = self._forward(1)
        stream.synchronize()
        # Keep host buffers alive for the graph's full lifetime. Copy all four
        # outputs back in the same replay without casting IDs to floating point.
        self.outputs = [torch.empty_like(t, device="cpu", pin_memory=True) for t in warm]
        try:
            graph = torch.cuda.CUDAGraph()
            with torch.cuda.graph(graph, stream=stream):
                for host, device in zip(self.outputs, self._forward(1), strict=True):
                    host.copy_(device, non_blocking=True)
        except RuntimeError:
            # Some CUDA drivers cannot capture this model. Keep eager inference.
            return
        # Replay a different, nonuniform image to catch stale input addresses
        # and channel or scaling differences before trusting any camera data.
        probe = np.arange(self.pixels[0].size, dtype=np.uint8).reshape(self.pixels[0].shape)
        expected = self.detector.predict_query_evidence([probe])
        self.pixels[0] = probe[:, :, ::-1]
        self._replay(graph)
        if self.detector._detections(*self.outputs, keep_queries=True) == expected:
            self.graph = graph

    def __call__(self, images):
        if not 1 <= len(images) <= len(self.pixels):
            raise ValueError("Invalid live UVH-26 batch size")
        for image in images:
            if image.dtype.name != "uint8" or image.ndim != 3 or image.shape[2] != 3 or not image.size:
                raise ValueError("UVH-26 expects nonempty BGR uint8 HWC frames")
        if self.graph is None:
            import numpy as np

            # Keep the original CPU transform too if startup validation failed.
            return self.detector.predict_query_evidence(
                [np.ascontiguousarray(image[:, :, ::-1]) for image in images]
            )
        for index, image in enumerate(images):
            if image.shape != self.pixels[index].shape:
                image = self.detector._resize(self.detector._from_rgb(image))
            self.pixels[index] = image
        torch = self.detector._torch
        with torch.inference_mode():
            if len(images) == 1:
                self._replay(self.graph)
                outputs = self.outputs
            else:
                # Preserve the exact requested batch shape, including short tails.
                outputs = self._forward(len(images))
            return self.detector._detections(*outputs, keep_queries=True)


def create_detector(repo_root: Path, device: str) -> UVH26Detector:
    assets = repo_root / ASSET_DIRECTORY
    for name, (_, expected) in ASSETS.items():
        # Constructor verifies and loads exactly the same in-memory bytes.
        if name != CHECKPOINT and not matches_sha256(assets / name, expected):
            raise RuntimeError(f"UVH-26 asset missing or changed: {name}. Run scripts/setup-uvh26.py.")
    if not matches_sha256(assets / SOURCE_ARCHIVE, SOURCE_ARCHIVE_HASH):
        raise RuntimeError("UVH-26 RT-DETRv2 source archive is missing or changed. Run scripts/setup-uvh26.py.")
    return UVH26Detector(assets, device)
