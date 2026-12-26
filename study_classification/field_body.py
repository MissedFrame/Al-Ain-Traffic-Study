"""Offline vehicle body and viewing-angle scores. No network or automatic survey edits."""
import json
from pathlib import Path

from study_classification.field_vehicle_views import digest

MODEL = "google/siglip-base-patch16-224"
REVISION = "7fd15f0689c79d79e38b1c2e2e2370a7bf2761ed"
FILES = {
    "model.safetensors": "2c63cb7d1f2e95ba501893cbb8faeb4ea9a3af295498d35097126228659c2af8",
    "config.json": "cd85b3d28829722820bcb89a2cfbb4160e55fd359249a3044da724166a8d9688",
    "spiece.model": "1e5036bed065526c3c212dfbe288752391797c4bb1a284aa18c9a0b23fcaf8ec",
    "tokenizer_config.json": "d6423dae508cc3a129d22ea443841c111832a1a73125b8f25ea8736951698bcb",
    "tokenizer.json": "c6e405cb7c670d56636a9402c81023a55bc6c3c53d89cf02b92f5c5005bfe920",
    "special_tokens_map.json": "2b6a1ff67a27e0df9ac0c7d93250fc0d87431c7b366b3d5669217104f9088a26",
    "preprocessor_config.json": "d11ccb80f15d358a11bdb070e92e2d889005874b7db15823d5f10d9b2533b14a",
}
BODIES = {
    "car": ("a passenger car", "a sedan or hatchback car", "an SUV or crossover passenger car"),
    "van": ("a tall cargo van", "a delivery van or minibus", "a passenger van with a high roof"),
    "pickup": ("a pickup truck", "a small commercial vehicle with a cargo bed"),
    "bus": ("a full sized bus", "a large public transit bus or coach"),
    "truck": ("a heavy truck or lorry", "a large commercial freight truck", "a tractor trailer truck"),
    "motorcycle": ("a rider on a motorcycle", "a motor scooter or motorbike", "a person driving a two wheeler"),
    "three_wheeler": ("a three wheeled auto rickshaw", "a tuk tuk taxi in traffic", "an Indian three wheeler"),
    "other": ("a bicycle or cyclist", "a pedestrian", "a road with no clear vehicle", "an obscured group of vehicles"),
}
ANGLES = {
    "side": ("a side view of a vehicle with both wheels visible", "the broad side of a vehicle"),
    "end": ("a front view of an oncoming vehicle", "a rear view of a vehicle driving away"),
    "roof": ("a top down aerial view of the roof of a vehicle", "a vehicle viewed from directly overhead"),
}
PROMPTS = ("a photo of {}.", "a traffic camera image of {}.")
AERIAL_PROMPTS = ("an aerial photograph of {} on the road.",
                  "a top down drone view of {}.", "an overhead traffic camera image of {}.")


class BodyScorer:
    def __init__(self, directory, device="cpu", *, aerial=False):
        import torch
        from transformers import SiglipModel, SiglipTokenizer

        directory = Path(directory)
        for name, expected in FILES.items():
            if digest(directory / name) != expected:
                raise ValueError(f"Body model file mismatch: {name}")
        self.torch = torch
        self.device = device
        self.aerial = aerial
        self.prompts = AERIAL_PROMPTS if aerial else PROMPTS
        self.net = SiglipModel.from_pretrained(str(directory), local_files_only=True,
                                              trust_remote_code=False, use_safetensors=True).eval()
        tokenizer = SiglipTokenizer.from_pretrained(str(directory), local_files_only=True)
        prompts = [template.format(desc) for descs in (BODIES | ANGLES).values()
                   for desc in descs for template in self.prompts]
        tokens = tokenizer(prompts, padding="max_length", max_length=64, truncation=True, return_tensors="pt")
        with torch.inference_mode():
            embeds = self.net.get_text_features(input_ids=tokens["input_ids"])
            split = [len(v)*len(self.prompts) for v in (BODIES | ANGLES).values()]
            self.groups = split
            self.text = torch.nn.functional.normalize(embeds, dim=-1).to(device)
            self.scale = float(self.net.logit_scale.exp())
        del self.net.text_model
        self.net.to(device)
        if device.startswith("cuda"):
            self.net.half()

    def score(self, directory, views):
        import numpy as np
        from PIL import Image, ImageFilter, ImageOps

        torch = self.torch
        images = []
        for view in views:
            file = directory / view["name"]
            if digest(file) != view["sha256"]:
                raise ValueError("Crop hash changed")
            with Image.open(file) as im:
                rgb = im.convert("RGB")
                if self.aerial:
                    # Preserve length-to-width ratio. A tall roof crop gets
                    # the same orientation as a vehicle moving horizontally.
                    if rgb.height > rgb.width:
                        rgb = rgb.transpose(Image.Transpose.ROTATE_90)
                    scale = 224 / max(rgb.size)
                    tile = np.asarray(rgb.resize(tuple(round(s*scale) for s in rgb.size),
                                                 Image.Resampling.LANCZOS))
                    delta = 224 - len(tile)
                    images.append(np.pad(tile, ((delta//2,delta-delta//2),(0,0),(0,0)), mode="edge"))
                    continue
                if view.get("pad", 0) >= .16:
                    # Use a mild luminance stretch and sharpening for small
                    # crops only. The second rendering is never another vote.
                    rgb = Image.blend(rgb, ImageOps.autocontrast(rgb, preserve_tone=True), .3)
                    rgb = rgb.resize((224,224), Image.Resampling.LANCZOS)
                    rgb = rgb.filter(ImageFilter.UnsharpMask(radius=1.8, percent=60, threshold=4))
                else:
                    rgb = rgb.resize((224,224), Image.Resampling.BICUBIC)
                images.append(np.asarray(rgb))
        with torch.inference_mode():
            batch = torch.from_numpy(np.stack(images)).to(self.device).permute(0,3,1,2).float()/127.5-1.
            visual = self.net.get_image_features(pixel_values=batch.to(self.net.dtype))
            logits = self.scale * (torch.nn.functional.normalize(visual.float(), dim=-1) @ self.text.T)
            # Average across templates, then pool the competing descriptions in each group.
            scores = []
            for part in logits.split(self.groups, dim=1):
                means = part.reshape(len(views), -1, len(self.prompts)).mean(-1)
                scores.append(torch.logsumexp(means, dim=1) - np.log(means.shape[1]))
            grouped = torch.stack(scores, dim=1)
            body = grouped[:, :len(BODIES)].softmax(dim=1).tolist()
            angle = grouped[:, len(BODIES):].softmax(dim=1).tolist()
        return [dict(body=dict(zip(BODIES, b, strict=True)), angle=dict(zip(ANGLES, a, strict=True)))
                for b,a in zip(body, angle, strict=True)]

    def run(self, directory, target, batch_size=16, *, names=None):
        directory = Path(directory)
        meta = json.loads((directory/"views.json").read_text(encoding="utf8"))
        views = meta["views"]
        if names is not None:
            views = [v for v in views if v["name"] in names]
        data = {}
        for idx in range(0, len(views), batch_size):
            batch = views[idx:idx+batch_size]
            for v,s in zip(batch, self.score(directory, batch), strict=True):
                data[v["name"]] = s
        report = dict(source=meta["source"], session=meta["session"], model=MODEL, revision=REVISION,
                      weights=FILES["model.safetensors"], index=digest(directory/"views.json"),
                      device=self.device, scores=data)
        if self.aerial:
            report["mode"] = "aerial_oriented_v1"
        with Path(target).open("x", encoding="utf8") as f:
            json.dump(report, f, allow_nan=False)
