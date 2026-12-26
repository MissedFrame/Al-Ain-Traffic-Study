"""Offline second pass. Keep model files local, pinned and separate from live capture."""
from hashlib import file_digest, sha256
from io import BytesIO
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / ".toolchain/itc-vision"
ENCODER = "google/siglip2-base-patch16-224"
AXLE = "oipi/axle-detection-and-counting"
REVISIONS = {ENCODER: "75de2d55ec2d0b4efc50b3e9ad70dba96a7b2fa2",
             AXLE: "c747d4575fb80a15b69b614133098696af0c6934"}
DIGESTS = {
    "config.json": "fe8b5fe6d5734360678fd71c11c21e1ea3364bd8598d34295d9206335973ffd7",
    "model.safetensors": "612923381c76ec5a9bed335d1c48827e3f2e506ac31b044b63b2031fadee6a0b",
    "preprocessor_config.json": "9b36b57ebaf20f09bf4c22100ccc21877ea6bfe5aead0c00c59f8af8ccefacfc",
    "special_tokens_map.json": "baec30ea10906f16adb8c18af7a34023002c1746542612b8b41c9f09e1351351",
    "tokenizer.json": "cb9140fae3ac5122c972d37adf83e1248471a38147ad76f8215c8872c6fd8322",
    "tokenizer.model": "61a7b147390c64585d6c3543dd6fc636906c9af3865a5548f27f31aee1d4c8e2",
    "tokenizer_config.json": "14afe629fe4959b9e0d51e1852b8d9f7ad074f90a1a7125a4fcdd17f06e78fc8",
    "axle.pt": "cfefbe933fd45359b1b3eb826e16358a1a54cfca5357b564429226d31196b827",
}

# Explicit distractors reduce pressure to force every image into a commissioned category.
DESCRIPTIONS = {
    "MC": ("a motorcycle with a rider", "a motor scooter or motorbike"),
    "CAR": ("a passenger car", "a sedan taxi or hatchback car", "an SUV passenger car"),
    "VAN": ("a small closed panel cargo van", "a light delivery van with an enclosed load area"),
    "BUS": ("a public transit bus with passenger windows", "a passenger coach bus", "a school bus"),
    "RIGID": ("a single unit rigid box truck with its cab directly attached to the cargo body",
              "a rigid dump truck or tipper lorry", "a medium goods truck without a trailer"),
    "ARTIC": ("a long semi truck pulling a separate articulated semi-trailer",
              "a tractor trailer combination truck with a separate trailer"),
    "PICKUP": ("a pickup truck with an open bed", "a pickup utility vehicle"),
    "MINIBUS": ("a minibus or passenger van with side windows", "a small shuttle van"),
    "THREE_WHEELER": ("a three wheeled auto rickshaw", "a tuk tuk"),
    "BICYCLE": ("a bicycle with a cyclist",),
    "OTHER": ("a pedestrian walking on a street", "a road surface or roadside object",
              "a construction machine or farm tractor", "a blurry partial view of traffic"),
}
TEMPLATES = ("a photo of {}.", "a traffic camera view of {} on a road.")


def verify_assets():
    for name, expected in DIGESTS.items():
        target = ASSETS / name if name == "axle.pt" else ASSETS / "siglip2" / name
        with target.open("rb") as f:
            if file_digest(f, "sha256").hexdigest() != expected:
                raise ValueError(f"Unexpected model file {name}. Run the ITC vision setup.")


def _axle(torch):
    # Never execute the classes embedded in a downloaded model. Load tensors through
    # the restricted loader, and build the known network from the local locked package.
    import ultralytics
    from ultralytics.nn.tasks import DetectionModel

    class Container(torch.nn.Module):
        pass

    data = (ASSETS / "axle.pt").read_bytes()
    if sha256(data).hexdigest() != DIGESTS["axle.pt"]:
        raise ValueError("Unexpected axle checkpoint")
    names = torch.serialization.get_unsafe_globals_in_checkpoint(BytesIO(data))
    if any(not n.startswith(("torch.nn.modules.", "ultralytics.nn.")) for n in names):
        raise ValueError("Unsupported checkpoint layout")
    with torch.serialization.safe_globals([(Container, n) for n in names] + [set]):
        state = torch.load(BytesIO(data), map_location="cpu", weights_only=True)["model"]
    if state.names != {0: "axle"}:
        raise ValueError("Unexpected axle detector labels")
    config = Path(ultralytics.__file__).parent / "cfg/models/v10/yolov10s.yaml"
    network = DetectionModel(str(config), nc=1, verbose=False)
    network.load_state_dict(state.state_dict(), strict=True)
    return network.eval()


def read_crop(base, view):
    from PIL import Image
    path = (base / view["path"]).resolve(strict=True)
    if not path.is_relative_to((base / "crops").resolve()) or path.suffix.lower() != ".jpg":
        raise ValueError("Expected a local crop referenced by the replay")
    data = path.read_bytes()
    if sha256(data).hexdigest() != view["sha256"]:
        raise ValueError("Crop checksum mismatch")
    with Image.open(BytesIO(data)) as image:
        if image.size != (view["width_px"], view["height_px"]):
            raise ValueError("Unexpected crop geometry")
        return image.convert("RGB")


class LocalVision:
    def __init__(self, device):
        verify_assets()
        os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", YOLO_OFFLINE="true",
                          YOLO_CONFIG_DIR=str(ASSETS / "config"), HF_HUB_DISABLE_TELEMETRY="1")
        # Run via the project's locked CUDA interpreter. The existing vision venv
        # supplies Ultralytics and OpenCV. No installed packages are modified.
        sys.path.extend([str(ASSETS / "packages"), str(ROOT / "vision-openvino/.venv/Lib/site-packages")])
        import torch
        from transformers import AutoTokenizer, AutoModel, AutoImageProcessor
        self.torch = torch
        self.device = device
        torch.set_num_threads(3)
        self.dtype = torch.float16 if device == "cuda" else torch.float32
        model = ASSETS / "siglip2"
        tokenizer = AutoTokenizer.from_pretrained(model, local_files_only=True)
        self.processor = AutoImageProcessor.from_pretrained(model, local_files_only=True, use_fast=False)
        self.encoder = AutoModel.from_pretrained(model, local_files_only=True, dtype=self.dtype).to(device).eval()
        self.detector = _axle(torch).to(device, dtype=self.dtype)
        tokens = [t.format(s) for prompts in DESCRIPTIONS.values() for s in prompts for t in TEMPLATES]
        ids = tokenizer(tokens, return_tensors="pt", padding="max_length", truncation=True, max_length=64).input_ids
        with torch.inference_mode():
            vectors = self.encoder.get_text_features(ids.to(device)).float()
            norm = torch.nn.functional.normalize
            paired = norm(vectors).reshape(-1, len(TEMPLATES), vectors.shape[-1]).mean(1)
            self.features = norm(paired).T * self.encoder.logit_scale.float().exp()

    def _bodies(self, images):
        torch = self.torch
        batch = self.processor(images=images, return_tensors="pt").pixel_values
        outputs = self.encoder.get_image_features(batch.to(self.device, dtype=self.dtype))
        scores = torch.nn.functional.normalize(outputs.float()) @ self.features
        scores = torch.stack([part.amax(1) for part in scores.split([len(v) for v in DESCRIPTIONS.values()], dim=1)], 1)
        return [dict(zip(DESCRIPTIONS, (round(s, 4) for s in row), strict=True)) for row in scores.tolist()]

    def _wheels(self, images):
        from PIL import Image
        import numpy as np
        torch = self.torch
        size = 448
        batch, offsets = [], []
        for im in images:
            factor = size / max(im.size)
            w, h = max(1, round(im.width * factor)), max(1, round(im.height * factor))
            left, top = (size - w) // 2, (size - h) // 2
            canvas = Image.new("RGB", (size, size), (114, 114, 114))
            canvas.paste(im.resize((w, h), Image.Resampling.BILINEAR), (left, top))
            offsets.append((left, top, w, h))
            batch.append(np.asarray(canvas))
        data = torch.from_numpy(np.stack(batch)).permute(0, 3, 1, 2).contiguous()
        result = self.detector(data.to(self.device, dtype=self.dtype) / 255)[0].float().cpu()
        for output, (x, y, w, h) in zip(result, offsets, strict=True):
            points = []
            for l, t, r, b, c, cls in output[output[:, 4] >= 0.28].tolist():
                px, py = ((l+r)/2 - x)/w, ((t+b)/2 - y)/h
                if cls == 0 and 0 < px < 1 and 0.37 < py < 1:
                    points.append([round(n, 4) for n in (px, py, (r-l)/w, (b-t)/h, c)])
            yield points

    def predict(self, base, views):
        images = [read_crop(base, v) for v in views]
        with self.torch.inference_mode():
            scores = self._bodies(images)
            # Restrict the wheel detector to plausible goods vehicles, including
            # close calls with vans, pickups, buses and passenger vehicles.
            idx = [i for i, s in enumerate(scores) if max(s.values()) - max(s["RIGID"], s["ARTIC"]) < 5]
            wheels = dict(zip(idx, self._wheels([images[i] for i in idx]), strict=True)) if idx else {}
        return [dict(frame=v["frame"], sha256=v["sha256"], scores=s, wheels=wheels.get(i, []))
                for i, (s, v) in enumerate(zip(scores, views, strict=True))]
