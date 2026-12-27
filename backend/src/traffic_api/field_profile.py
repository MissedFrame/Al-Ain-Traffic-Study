"""Field defaults shared by the API, the launchers and the isolated vision worker."""

DEFAULT_REQUESTS = 3
DEFAULT_BATCH_SIZE = 1
DEFAULT_CAPACITY_PROFILE = True
DEFAULT_COMPACT_PREPARE = True
MAX_CAMERAS = 22
CAMERA_IDS = tuple(f"cam{i:02d}" for i in range(1, MAX_CAMERAS + 1))
CAMERA_ID_PATTERN = "^(?:" + "|".join(CAMERA_IDS) + ")$"
OVERHEAD_PROFILES = ("overhead", "overhead_precision", "overhead_consensus")


def scene_options(scene):
    """Per-camera options are part of a job, never shared worker startup flags."""
    if scene is None:
        return {}
    if scene not in ("coverage", "dense", "dense_recovery", "hsr_precision", "parallel_precision", "dense_precision", *OVERHEAD_PROFILES):
        raise ValueError("Unknown field scene profile")
    return {"scene_profile": scene}


def with_profile_defaults(values):
    """Resolve omitted options identically for field cameras and the pilot CLI.

    Keep an explicit one/two-request profile on its old preparation and
    scheduling path. Batch four also retains its former detector setting.
    Never override an explicitly selected switch, even if it is invalid.
    """
    settings = dict(values)
    batch = settings.get("batch_size", DEFAULT_BATCH_SIZE)
    cuda = settings.get("detector_backend", "openvino") == "cuda"
    if "requests" not in settings:
        legacy = batch == 4 or settings.get("capacity_profile") is False
        settings["requests"] = 2 if legacy else DEFAULT_REQUESTS
    production = settings["requests"] == 3 and batch == 1 and not cuda
    settings.setdefault("compact_prepare", DEFAULT_COMPACT_PREPARE if production else False)
    settings.setdefault(
        "capacity_profile",
        DEFAULT_CAPACITY_PROFILE if production else bool(settings["compact_prepare"] or cuda or settings["requests"] == 3),
    )
    return settings


def inference_profile(config):
    """Keep the original wire shape when compact preparation is disabled."""
    values = dict(batch_size=config.batch_size, requests=config.requests,
                  crossing_review=config.crossing_review)
    if config.compact_prepare:
        values["compact_prepare"] = True
    if config.detector_backend != "openvino":
        values["detector_backend"] = config.detector_backend
    return values


def validate_options(config):
    if not config.capacity_profile and (
        config.requests == 3 or config.compact_prepare or config.detector_backend != "openvino"
    ):
        raise ValueError("Three requests, compact preparation and CUDA detection require capacity scheduling.")
    if config.compact_prepare and config.batch_size != 1:
        raise ValueError("Compact preparation requires UVH batch one.")
    if config.detector_backend == "cuda" and (config.requests != 1 or config.batch_size != 1):
        raise ValueError("The GPU detector requires one request and UVH batch one.")
