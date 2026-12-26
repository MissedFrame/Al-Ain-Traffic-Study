"""Verified wheel detection on isolated per-track crops, independent of the survey classifier."""
import json
from pathlib import Path

from study_classification.field_vehicle_views import digest

MODEL = "suniltvl/truck-wheel-detector-yolov8-model"
REVISION = "ad71f59da52337e11a58d93a2469f1e945afdce2"
WEIGHTS = "152261840f69ec27423076ca1713f1924327d6cbe4c4bf4e90b674a1f872bcbe"
SIDE = 320


class _Container:
    """Inert state holder. No checkpoint object becomes part of the running network."""


def tensors(node, prefix=""):
    for which in ("_parameters", "_buffers"):
        for name, value in getattr(node, which, {}).items():
            if value is not None:
                yield prefix + name, value.detach()
    for name, child in node._modules.items():
        if child is not None:
            yield from tensors(child, prefix + name + ".")


def load_network(path):
    if digest(path) != WEIGHTS:
        raise ValueError("Wrong wheel model")
    import torch
    from ultralytics.nn.tasks import DetectionModel

    # Only load tensors. Rebuild the exact architecture from the installed package.
    symbols = [
        "ultralytics.nn.tasks.DetectionModel",
        *("ultralytics.nn.modules." + n for n in ("block.C2f","block.Bottleneck","block.DFL","block.SPPF",
                                                  "conv.Concat","conv.Conv","head.Detect")),
        *("torch.nn.modules." + n for n in ("conv.Conv2d","batchnorm.BatchNorm2d","activation.SiLU",
                                            "container.ModuleList","container.Sequential","linear.Identity",
                                            "upsampling.Upsample","pooling.MaxPool2d")),
    ]
    with torch.serialization.safe_globals([(_Container, name) for name in symbols]):
        saved = torch.load(path, map_location="cpu", weights_only=True)["model"]
    if saved.names != {0: "Truck", 1: "Tire"}:
        raise ValueError("Unexpected class vocabulary")
    net = DetectionModel("yolov8n.yaml", nc=2, verbose=False)
    net.load_state_dict(dict(tensors(saved)), strict=True)
    return net.float().eval().fuse(verbose=False)


class WheelScorer:
    def __init__(self, weights, threads=5, *, device="cpu"):
        import torch
        import cv2
        torch.set_num_threads(threads)
        cv2.setNumThreads(1)
        self.device = device
        self.net = load_network(weights).to(device)

    def score(self, directory, views, *, lower=False):
        import cv2
        import torch
        from torchvision.ops import nms
        import numpy as np

        side = 448 if lower else SIDE
        batch = np.full((len(views), side, side, 3), 114, np.uint8)
        transforms = []
        for i, view in enumerate(views):
            file = directory / view["name"]
            if digest(file) != view["sha256"]:
                raise ValueError("Crop hash changed")
            image = cv2.imdecode(np.frombuffer(file.read_bytes(), dtype=np.uint8), cv2.IMREAD_COLOR)
            full_height = image.shape[0]
            offset = int(.33 * full_height) if lower else 0
            image = image[offset:]
            h, w = image.shape[:2]
            ratio = side / max(h, w)
            width, height = max(1,round(w*ratio)), max(1,round(h*ratio))
            l, t = (side-width)//2, (side-height)//2
            batch[i,t:t+height,l:l+width] = cv2.resize(image,(width,height))[:,:,::-1]
            transforms.append((l,t,width,height,offset/full_height))
        with torch.inference_mode():
            pixels = torch.from_numpy(batch).to(self.device).permute(0,3,1,2)
            # Transfer one batch back for deterministic CPU NMS and geometry.
            output = self.net(pixels.float()/255.)[0].cpu()
            for data, (l,t,width,height,cut) in zip(output, transforms, strict=True):
                # Use only the Tire plane. The Truck plane is not a study-class vote.
                xywh = data[:4, data[5] >= .35].T
                conf = data[5, data[5] >= .35]
                boxes = torch.cat((xywh[:,:2]-xywh[:,2:]/2,xywh[:,:2]+xywh[:,2:]/2),dim=1)
                selected = nms(boxes, conf, .45)[:10]
                tires = []
                for j in selected.tolist():
                    cx,cy,w,h = xywh[j].tolist()
                    x,y = (cx-l)/width, cut + (1-cut)*(cy-t)/height
                    size = (1-cut)*h/height
                    if (.02 <= x <= .98 and .38 <= y <= .99 and .035 <= size <= .65
                            and .18 <= w/h <= 1.55 and w <= width):
                        tires.append([round(val,5) for val in (x,y,w/width,size,float(conf[j]))])
                yield tires

    def run(self, directory, target, batch_size=12, *, recovery=False, overhead=False, names=None):
        directory = Path(directory)
        meta = json.loads((directory/"views.json").read_text(encoding="utf8"))
        views = meta["views"]
        if names is not None:
            views = [v for v in views if v["name"] in names]
        data = {v["name"]: [] for v in views}
        if recovery:
            views = [v for v in views if not overhead and v["width"] >= 70 and v["height"] >= 45]
        for idx in range(0, len(views), batch_size):
            batch = views[idx:idx+batch_size]
            for v,s in zip(batch, self.score(directory, batch), strict=True):
                data[v["name"]] = s
            if recovery:
                for v, extra in zip(batch, self.score(directory, batch, lower=True), strict=True):
                    key = v["name"]
                    data[key] = merge_tires(data[key], extra)
        report = dict(source=meta["source"], session=meta["session"], model=MODEL, revision=REVISION,
                      weights=WEIGHTS, index=digest(directory/"views.json"), scores=data, device=self.device)
        if recovery:
            report["mode"] = "overhead_disabled" if overhead else "full_and_lower"
        with Path(target).open("x", encoding="utf8") as f:
            json.dump(report, f, allow_nan=False)


def merge_tires(full, lower):
    """Suppress repeated detections of the same tire at two scales in a single frame."""
    kept = []
    for tire in sorted(full + lower, key=lambda b: -b[4]):
        x,y,w,h,_ = tire
        if any(abs(x-u) < .55*max(w,a) and abs(y-v) < .55*max(h,b) for u,v,a,b,_ in kept):
            continue
        kept.append(tire)
    return kept[:10]
