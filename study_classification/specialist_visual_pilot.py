"""Exploratory zero-shot vehicle body classification on verified track crops."""

from math import isfinite
from study_classification.visual_pilot import (
    BALANCED_STUDY_POLICY, CLIP_PAD_RGB, INPUT_SIDE, MODEL_ID, MODEL_REVISION, MODEL_SHA256,
    SUBTYPE_CLASSES, VIEW_COUNT, TinyClipScorer, _balanced_study_scores, _view, decide_views,
)


POLICY_ID = "tinyclip_vehicle_specialists_v1"
MIN_MOTORCYCLE_CONFIDENCE = 0.50
MIN_MOTORCYCLE_AGREEMENT = 0.80
MIN_MOTORCYCLE_SPAN_US = 400_000
MIN_VAN_HEIGHT_TO_WIDTH = 0.60
MIN_VAN_CLASS_SCORE = 0.25

TEMPLATES = ("A traffic camera image of {}.", "A vehicle in a road surveillance crop, {}.")
BODY_DESCRIPTIONS = {
    "LV": (
        "a passenger car with a low cabin, a sedan, or a hatchback",
        "a sport utility vehicle, a crossover, or a station wagon",
        "a light pickup truck with a separate open cargo bed",
    ),
    "MV": (
        "a compact cargo van with a tall box-shaped body and enclosed load space",
        "a passenger minivan with sliding side doors and a tall cabin",
        "a short minibus or van with an upright body and rows of side windows",
    ),
}


class VehicleBodyScorer(TinyClipScorer):
    def __init__(self, model_dir, *, threads=4):
        super().__init__(model_dir, threads=threads)
        descriptions = [template.format(description)
                        for group in BODY_DESCRIPTIONS.values() for description in group for template in TEMPLATES]
        tokens = self.processor.tokenizer(descriptions, padding=True, truncation=True,
                                          max_length=77, return_tensors="pt").to("cpu")
        with self.torch.inference_mode():
            text = self._normalized(self.model.get_text_features(**tokens))
            prototypes = text.reshape(len(BODY_DESCRIPTIONS), -1, text.shape[-1]).mean(dim=1)
            self.body_prototypes = self.torch.nn.functional.normalize(prototypes, dim=-1)
        self.runtime = {
            **self.runtime, "id": MODEL_ID, "revision": MODEL_REVISION, "weights_sha256": MODEL_SHA256,
            "policy_id": POLICY_ID, "score_kind": "prompt_softmax_and_body_cosine", "templates": TEMPLATES,
            "body_descriptions": BODY_DESCRIPTIONS, "min_motorcycle_confidence": MIN_MOTORCYCLE_CONFIDENCE,
            "min_motorcycle_agreement": MIN_MOTORCYCLE_AGREEMENT, "min_motorcycle_span_us": MIN_MOTORCYCLE_SPAN_US,
            "min_van_height_to_width": MIN_VAN_HEIGHT_TO_WIDTH, "min_van_class_score": MIN_VAN_CLASS_SCORE,
        }

    def score(self, images):
        from PIL import Image, ImageOps

        padded = [ImageOps.pad(image, (INPUT_SIDE, INPUT_SIDE), method=Image.Resampling.BICUBIC,
                               color=CLIP_PAD_RGB) for image in images]
        try:
            pixels = self.processor.image_processor(padded, return_tensors="pt").to("cpu")
        finally:
            for image in padded:
                image.close()
        with self.torch.inference_mode():
            features = self._normalized(self.model.get_image_features(**pixels))
            cosines = (features @ self.body_prototypes.T).tolist()
            probabilities = (self.logit_scale * (features @ self.text.T)).softmax(dim=-1).tolist()
        return [
            {"body_cosines": dict(zip(BODY_DESCRIPTIONS, body, strict=True)),
             "original_prompt_scores": dict(zip(SUBTYPE_CLASSES, prompts, strict=True))}
            for body, prompts in zip(cosines, probabilities, strict=True)
        ]


def create_scorer(model_dir, *, threads=4):
    return VehicleBodyScorer(model_dir, threads=threads)


def _motorcycle_agrees(observations):
    """Require sustained confident motorcycle observations at unique times."""
    observed = {}
    for row in observations:
        pts, label, confidence = row["elapsed_us"], row["label"], row["confidence"]
        if (type(pts) is not int or pts < 0 or pts in observed or type(confidence) not in (int, float)
                or not isfinite(confidence) or not 0 <= confidence <= 1):
            raise ValueError("Invalid observed detector evidence")
        observed[pts] = label, confidence
    support = sorted(pts for pts, (label, score) in observed.items()
                     if label == "motorcycle" and score >= MIN_MOTORCYCLE_CONFIDENCE)
    return (len(support) >= VIEW_COUNT and len(support) >= MIN_MOTORCYCLE_AGREEMENT * len(observed)
            and support[-1] - support[0] >= MIN_MOTORCYCLE_SPAN_US)


def decide_track(view_results, detector_evidence):
    """Retain the balanced baseline and test two narrow evidence-based recoveries."""
    scored = [view for view in view_results if view.get("scores") is not None]
    if len(scored) != VIEW_COUNT:
        return None, "insufficient_views"
    if len({view["pts"] for view in scored}) != VIEW_COUNT:
        raise ValueError("Scored views must have distinct source timestamps")
    raw = []
    for crop in scored:
        scores = crop["scores"]
        body = scores["body_cosines"]
        if (body.keys() != BODY_DESCRIPTIONS.keys() or any(
            type(value) not in (int, float) or not isfinite(value) or not -1 <= value <= 1 for value in body.values()
        )):
            raise ValueError("Expected finite cosine similarity scores for every body prototype")
        if any(type(crop[key]) is not int or crop[key] <= 0 for key in ("height_px", "width_px")):
            raise ValueError("Expected positive native crop dimensions")
        raw.append(_view(crop["pts"], scores["original_prompt_scores"]))

    accepted, reason = decide_views(raw, policy=BALANCED_STUDY_POLICY)
    if accepted is not None:
        return accepted, reason

    balanced = [_balanced_study_scores(view) for view in raw]
    if all(scores["MC"] > max(value for label, value in scores.items() if label != "MC") for scores in balanced) and all(
        view["scores"]["motorcycle"] > max(view["scores"]["person"], view["scores"]["bicycle"]) for view in raw
    ) and _motorcycle_agrees(detector_evidence.get("observations", ())):
        return "MC", "persistent_motorcycle_with_visual_support"

    # The enclosed-van specialist uses the original five-way class ranking,
    # an explicit van/car contrast and a conservative tall-body cue. The
    # latter can withhold side-on or clipped vans and is not a general size rule.
    if all(scores["MV"] >= MIN_VAN_CLASS_SCORE and scores["MV"] > max(
        value for label, value in scores.items() if label != "MV"
    ) for scores in balanced) and all(
        crop["height_px"] >= MIN_VAN_HEIGHT_TO_WIDTH * crop["width_px"]
        and crop["scores"]["body_cosines"]["MV"] > crop["scores"]["body_cosines"]["LV"] for crop in scored
    ):
        return "MV", "consistent_enclosed_van_body"
    return None, reason
